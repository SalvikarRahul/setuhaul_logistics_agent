from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app import auth, config
from app.auth import AuthError, Coordinator, Driver, current_coordinator, current_driver
from app.db import get_connection
from app.errors import ServiceError
from app.ratelimit import SlidingWindow

STATIC_DIR = Path(__file__).resolve().parent / "static"
REFRESH_MAX_AGE = 30 * 24 * 3600  # matches the Cognito refresh-token lifetime

login_ip_limiter = SlidingWindow(config.RATE_LOGIN_PER_IP)
login_user_limiter = SlidingWindow(config.RATE_LOGIN_PER_USER)
chat_limiter = SlidingWindow(config.RATE_CHAT_PER_DRIVER)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    from app.migrations import apply_migrations

    conn = get_connection()
    try:
        apply_migrations(conn)
    finally:
        conn.close()
    yield


app = FastAPI(title="SetuHaul Driver Chat", lifespan=lifespan)


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "unknown")


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    phone: str = Field(description="Driver mobile number, or a coordinator's email")
    password: str


class NewPasswordRequest(BaseModel):
    phone: str
    session: str
    new_password: str


def _is_https(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", request.url.scheme)
    return proto.split(",")[0].strip() == "https"


def _set_session_cookies(request: Request, response: Response, tokens: auth.TokenSet) -> dict:
    claims = auth.verify_id_token(tokens.id_token)
    secure = _is_https(request)
    response.set_cookie(
        auth.ID_COOKIE, tokens.id_token,
        max_age=tokens.expires_in, httponly=True, secure=secure, samesite="strict", path="/",
    )
    if tokens.refresh_token:
        for name, value in (
            (auth.REFRESH_COOKIE, tokens.refresh_token),
            (auth.USER_COOKIE, claims.get("cognito:username", claims["sub"])),
        ):
            response.set_cookie(
                name, value, max_age=REFRESH_MAX_AGE, httponly=True, secure=secure,
                samesite="strict", path=auth.REFRESH_COOKIE_PATH,
            )
    return claims


def _clear_session_cookies(response: Response) -> None:
    response.delete_cookie(auth.ID_COOKIE, path="/")
    response.delete_cookie(auth.REFRESH_COOKIE, path=auth.REFRESH_COOKIE_PATH)
    response.delete_cookie(auth.USER_COOKIE, path=auth.REFRESH_COOKIE_PATH)


def _me_payload(claims: dict) -> dict:
    """Who is signed in. Drivers are checked against the drivers table (exists,
    not suspended) so a bad account fails at login, not on the first chat."""
    driver_id = claims.get("custom:driver_id")
    if driver_id:
        from app.service import get_driver_profile

        conn = get_connection()
        try:
            profile = get_driver_profile(conn, driver_id)
        finally:
            conn.close()
        if profile is None or profile["driver_status"] in ("SUSPENDED", "INACTIVE"):
            raise AuthError("This driver account is not active. Contact operations.", 403)
        return {"role": "driver", "driver_id": profile["driver_id"], "driver_name": profile["driver_name"]}
    if auth.is_coordinator(claims):
        return {"role": "coordinator", "name": claims.get("name") or claims.get("email"),
                "username": claims.get("email") or claims.get("cognito:username")}
    raise AuthError("This account has no SetuHaul role. Contact operations.", 403)


@app.post("/auth/login")
def login(req: LoginRequest, request: Request, response: Response):
    login_ip_limiter.check(_client_ip(request))
    login_user_limiter.check((req.phone or "").strip().lower())
    try:
        result = auth.login(req.phone, req.password)
        if "challenge" in result:
            return {"challenge": result["challenge"], "session": result["session"], "phone": result["username"]}
        claims = _set_session_cookies(request, response, result["tokens"])
        return _me_payload(claims)
    except AuthError as e:
        _clear_session_cookies(response)
        raise HTTPException(status_code=e.status, detail=str(e)) from e


@app.post("/auth/new-password")
def new_password(req: NewPasswordRequest, request: Request, response: Response):
    login_ip_limiter.check(_client_ip(request))
    try:
        tokens = auth.complete_new_password(req.phone, req.session, req.new_password)
        claims = _set_session_cookies(request, response, tokens)
        return _me_payload(claims)
    except AuthError as e:
        raise HTTPException(status_code=e.status, detail=str(e)) from e


@app.post("/auth/refresh")
def refresh(request: Request, response: Response):
    refresh_token = request.cookies.get(auth.REFRESH_COOKIE)
    username = request.cookies.get(auth.USER_COOKIE)
    if not refresh_token or not username:
        raise HTTPException(status_code=401, detail="Not signed in.")
    try:
        tokens = auth.refresh(username, refresh_token)
        claims = _set_session_cookies(request, response, tokens)
        return _me_payload(claims)
    except AuthError as e:
        _clear_session_cookies(response)
        raise HTTPException(status_code=e.status, detail=str(e)) from e


@app.post("/auth/logout")
def logout(request: Request, response: Response):
    refresh_token = request.cookies.get(auth.REFRESH_COOKIE)
    if refresh_token:
        auth.revoke(refresh_token)
    _clear_session_cookies(response)
    return {"signed_out": True}


@app.get("/auth/session")
def session(request: Request, response: Response):
    """Session probe for the UI. Always 200 (no console noise for a signed-out
    visitor). If the ID token has expired but a refresh token is present, it
    refreshes server-side and re-issues the cookie."""
    try:
        token = request.cookies.get(auth.ID_COOKIE)
        if token:
            try:
                return {"authenticated": True, **_me_payload(auth.verify_id_token(token))}
            except AuthError as e:
                if e.status == 503:
                    raise
        refresh_token = request.cookies.get(auth.REFRESH_COOKIE)
        username = request.cookies.get(auth.USER_COOKIE)
        if refresh_token and username:
            try:
                claims = _set_session_cookies(request, response, auth.refresh(username, refresh_token))
                return {"authenticated": True, **_me_payload(claims)}
            except AuthError as e:
                if e.status == 503:
                    raise
                _clear_session_cookies(response)
        return {"authenticated": False}
    except AuthError as e:  # login not configured / Cognito unreachable
        return {"authenticated": False, "error": str(e)}


@app.get("/auth/me")
def me(driver: Driver = Depends(current_driver)):
    return {"role": "driver", "driver_id": driver.driver_id, "driver_name": driver.driver_name}


# ---------------------------------------------------------------------------
# Chat (driver identity comes only from the verified session)
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=config.MAX_MESSAGE_CHARS)


class ChatResponse(BaseModel):
    thread_id: str
    reply: str
    escalated: bool


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, driver: Driver = Depends(current_driver)):
    chat_limiter.check(driver.driver_id)
    # Imported lazily so the API can boot (and its non-LLM routes work) even
    # if OPENROUTER_API_KEY isn't set yet. The error surfaces per-request instead.
    from app.agent import handle_driver_message

    conn = get_connection()
    try:
        result = handle_driver_message(conn, driver.driver_id, req.message.strip())
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e
    finally:
        conn.close()
    return result


@app.get("/chat/history")
def chat_history(driver: Driver = Depends(current_driver)):
    from app import service as svc

    conn = get_connection()
    try:
        return svc.get_driver_thread_history(conn, driver.driver_id)
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Coordinator console API ("manual first": the same engine the agent uses)
# ---------------------------------------------------------------------------

def _ops_call(fn, *args, **kwargs):
    conn = get_connection()
    try:
        return fn(conn, *args, **kwargs)
    except ServiceError as e:
        raise HTTPException(status_code=409, detail=f"{type(e).__name__}: {e}") from e
    finally:
        conn.close()


class BookRequest(BaseModel):
    shipment_id: str
    slot_id: str


class DecisionRequest(BaseModel):
    note: str | None = Field(default=None, max_length=500)


@app.get("/ops/facilities")
def ops_facilities(_: Coordinator = Depends(current_coordinator)):
    from app import ops
    return _ops_call(ops.facilities)


@app.get("/ops/at-risk")
def ops_at_risk(facility_id: str | None = None, as_of: str | None = None,
                _: Coordinator = Depends(current_coordinator)):
    from app import scheduler

    def run(conn):
        notified = {r["appointment_id"] for r in conn.execute("SELECT appointment_id FROM proactive_notifications")}
        items = scheduler.find_at_risk(conn, facility_id, as_of)
        for it in items:
            it["driver_notified"] = it["appointment_id"] in notified
            it["suggestions"] = [s.as_dict() for s in scheduler.rank_slots(conn, it["shipment_id"], limit=3)]
        return items
    return _ops_call(run)


@app.get("/ops/shipments/{shipment_id}/suggestions")
def ops_suggestions(shipment_id: str, after_ts: str | None = None, not_after_ts: str | None = None,
                    _: Coordinator = Depends(current_coordinator)):
    from app import scheduler
    return _ops_call(lambda c: [s.as_dict() for s in scheduler.rank_slots(
        c, shipment_id, after_ts=after_ts, not_after_ts=not_after_ts, limit=5)])


@app.get("/ops/facilities/{facility_id}/plan")
def ops_plan(facility_id: str, _: Coordinator = Depends(current_coordinator)):
    from app import scheduler
    return _ops_call(lambda c: {"plan": scheduler.plan_facility(c, facility_id),
                                "baseline": scheduler.baseline_plan(c, facility_id)})


@app.post("/ops/book")
def ops_book(req: BookRequest, _: Coordinator = Depends(current_coordinator)):
    from app import service as svc
    return _ops_call(svc.request_appointment, req.shipment_id, req.slot_id, booking_source="SCHEDULING_TOOL")


@app.post("/ops/shipments/{shipment_id}/notify")
def ops_notify(shipment_id: str, who: Coordinator = Depends(current_coordinator)):
    from app import ops
    return _ops_call(ops.notify_at_risk, shipment_id, created_by=who.username)


@app.post("/ops/shipments/{shipment_id}/swap-proposal")
def ops_propose_swap(shipment_id: str, _: Coordinator = Depends(current_coordinator)):
    from app import ops
    return _ops_call(ops.create_swap_proposal, shipment_id)


@app.get("/ops/proposals")
def ops_proposals(status: str | None = "PENDING", _: Coordinator = Depends(current_coordinator)):
    from app import ops
    return _ops_call(ops.list_proposals, None if status == "ALL" else status)


@app.post("/ops/proposals/{proposal_id}/approve")
def ops_approve(proposal_id: str, req: DecisionRequest, who: Coordinator = Depends(current_coordinator)):
    from app import ops
    return _ops_call(ops.decide_proposal, proposal_id, True, who.username, req.note)


@app.post("/ops/proposals/{proposal_id}/reject")
def ops_reject(proposal_id: str, req: DecisionRequest, who: Coordinator = Depends(current_coordinator)):
    from app import ops
    return _ops_call(ops.decide_proposal, proposal_id, False, who.username, req.note)


@app.get("/ops/escalations")
def ops_escalations(_: Coordinator = Depends(current_coordinator)):
    from app import ops
    return _ops_call(ops.list_escalations)


@app.get("/ops/exceptions")
def ops_exceptions(open_only: bool = True, _: Coordinator = Depends(current_coordinator)):
    from app import ops
    return _ops_call(ops.list_exceptions, open_only)


@app.get("/health")
def health():
    return {"status": "ok"}


# Serves app/static/index.html at "/" (and ops.html at /ops.html).
# Mounted last so it never shadows the API routes above.
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
