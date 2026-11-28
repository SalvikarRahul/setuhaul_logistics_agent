from pathlib import Path

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from app import auth
from app.auth import AuthError, Driver, current_driver
from app.db import get_connection

app = FastAPI(title="SetuHaul Driver Chat")

STATIC_DIR = Path(__file__).resolve().parent / "static"
REFRESH_MAX_AGE = 30 * 24 * 3600  # matches the Cognito refresh-token lifetime


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------

class LoginRequest(BaseModel):
    phone: str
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
    # Run the same checks as current_driver (driver exists and is active), so
    # a login for an unlinked or suspended account fails here, not on first chat.
    from app.service import get_driver_profile

    conn = get_connection()
    try:
        profile = get_driver_profile(conn, claims["custom:driver_id"])
    finally:
        conn.close()
    if profile is None or profile["driver_status"] in ("SUSPENDED", "INACTIVE"):
        raise AuthError("This driver account is not active. Contact operations.", 403)
    return {"driver_id": profile["driver_id"], "driver_name": profile["driver_name"]}


@app.post("/auth/login")
def login(req: LoginRequest, request: Request, response: Response):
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
    return {"driver_id": driver.driver_id, "driver_name": driver.driver_name}


# ---------------------------------------------------------------------------
# Chat (driver identity comes only from the verified session)
# ---------------------------------------------------------------------------

class ChatRequest(BaseModel):
    message: str


class ChatResponse(BaseModel):
    thread_id: str
    reply: str
    escalated: bool


@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest, driver: Driver = Depends(current_driver)):
    # Imported lazily so the API can boot (and its non-LLM routes work) even
    # if OPENROUTER_API_KEY isn't set yet. The error surfaces per-request instead.
    from app.agent import handle_driver_message

    conn = get_connection()
    try:
        result = handle_driver_message(conn, driver.driver_id, req.message)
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


@app.get("/health")
def health():
    return {"status": "ok"}


# Serves app/static/index.html at "/" and any other files in that directory.
# Mounted last so it never shadows the API routes above.
app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="static")
