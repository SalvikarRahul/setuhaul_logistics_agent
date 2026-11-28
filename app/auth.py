"""Driver authentication via Amazon Cognito.

Flow:
  browser --(phone, password)--> POST /auth/login --> Cognito InitiateAuth
          <--- httpOnly cookies (ID token, refresh token) ---
  browser --(cookie)--> /chat --> current_driver() verifies the ID token
                                  locally against the pool's JWKS and reads
                                  custom:driver_id.

The client secret never leaves the server. Cognito's auth endpoints are
public, so we call them over plain HTTPS (no boto3 or AWS credentials). The
identity the rest of the app trusts is the `custom:driver_id` claim, which
only the admin provisioning script can write (see
scripts/provision_drivers.py).
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import ssl
from dataclasses import dataclass
from functools import lru_cache

import certifi
import httpx
import jwt
from fastapi import HTTPException, Request

from app import config

ID_COOKIE = "sh_id"
REFRESH_COOKIE = "sh_rt"
USER_COOKIE = "sh_user"  # Cognito username (sub), needed for refresh SECRET_HASH
REFRESH_COOKIE_PATH = "/auth"


class AuthError(Exception):
    """Raised for any login/token problem. `status` maps to the HTTP code."""

    def __init__(self, message: str, status: int = 401):
        super().__init__(message)
        self.status = status


@dataclass
class TokenSet:
    id_token: str
    expires_in: int
    refresh_token: str | None = None


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _require_config() -> None:
    missing = [
        name
        for name in ("COGNITO_REGION", "COGNITO_USER_POOL_ID", "COGNITO_CLIENT_ID", "COGNITO_CLIENT_SECRET")
        if not getattr(config, name)
    ]
    if missing:
        raise AuthError(f"Login is not configured on the server (missing {', '.join(missing)}).", 503)


def issuer() -> str:
    return f"https://cognito-idp.{config.COGNITO_REGION}.amazonaws.com/{config.COGNITO_USER_POOL_ID}"


def normalize_phone(raw: str) -> str:
    """Accept '9000010001', '+91 90000 10001', '+91-9000010001' -> '+919000010001'."""
    raw = (raw or "").strip()
    digits = re.sub(r"\D", "", raw)
    if raw.startswith("+"):
        e164 = "+" + digits
    elif len(digits) == 10:
        e164 = config.DEFAULT_COUNTRY_CODE + digits
    elif len(digits) == 12 and digits.startswith(config.DEFAULT_COUNTRY_CODE.lstrip("+")):
        e164 = "+" + digits
    else:
        e164 = "+" + digits
    if not re.fullmatch(r"\+\d{10,15}", e164):
        raise AuthError("Enter a valid mobile number, e.g. 9000010001.", 400)
    return e164


def secret_hash(username: str) -> str:
    """Base64(HMAC-SHA256(client_secret, username + client_id)), which proves to
    Cognito that the request comes from our configured app client."""
    digest = hmac.new(
        config.COGNITO_CLIENT_SECRET.encode(),
        (username + config.COGNITO_CLIENT_ID).encode(),
        hashlib.sha256,
    ).digest()
    return base64.b64encode(digest).decode()


# ---------------------------------------------------------------------------
# Cognito API calls
# ---------------------------------------------------------------------------

_FRIENDLY_ERRORS = {
    # Same message for wrong password and unknown user, so phone numbers can't be enumerated.
    "NotAuthorizedException": ("Incorrect mobile number or password.", 401),
    "UserNotFoundException": ("Incorrect mobile number or password.", 401),
    "UserNotConfirmedException": ("This account is not activated yet. Contact operations.", 403),
    "PasswordResetRequiredException": ("A password reset is required. Contact operations.", 403),
    "TooManyRequestsException": ("Too many attempts. Please wait a minute and try again.", 429),
    "LimitExceededException": ("Too many attempts. Please wait a minute and try again.", 429),
    "InvalidPasswordException": ("That password doesn't meet the policy (8+ chars, upper, lower, number, symbol).", 400),
}


def _cognito(action: str, payload: dict) -> dict:
    _require_config()
    try:
        resp = httpx.post(
            f"https://cognito-idp.{config.COGNITO_REGION}.amazonaws.com/",
            headers={
                "Content-Type": "application/x-amz-json-1.1",
                "X-Amz-Target": f"AWSCognitoIdentityProviderService.{action}",
            },
            json=payload,
            timeout=10,
        )
    except httpx.HTTPError as exc:
        raise AuthError("Could not reach the login service. Try again.", 503) from exc

    body = resp.json() if resp.content else {}
    if resp.status_code != 200:
        code = (body.get("__type") or "").split("#")[-1]
        if code == "NotAuthorizedException" and "refresh" in (body.get("message") or "").lower():
            raise AuthError("Your session has expired. Please sign in again.", 401)
        message, status = _FRIENDLY_ERRORS.get(code, (f"Login failed ({code or resp.status_code}).", 401))
        raise AuthError(message, status)
    return body


def _token_set(result: dict, refresh_token: str | None = None) -> TokenSet:
    return TokenSet(
        id_token=result["IdToken"],
        expires_in=int(result.get("ExpiresIn", 3600)),
        refresh_token=result.get("RefreshToken", refresh_token),
    )


def normalize_username(raw: str) -> str:
    """Drivers sign in with a mobile number, coordinators with an email."""
    raw = (raw or "").strip()
    if "@" in raw:
        if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", raw):
            raise AuthError("Enter a valid email address.", 400)
        return raw.lower()
    return normalize_phone(raw)


def login(phone: str, password: str) -> dict:
    """Returns {'tokens': TokenSet} on success, or
    {'challenge': 'NEW_PASSWORD_REQUIRED', 'session': ..., 'username': ...}.
    `phone` may also be an email (coordinator accounts)."""
    username = normalize_username(phone)
    if not password:
        raise AuthError("Enter your password.", 400)
    body = _cognito(
        "InitiateAuth",
        {
            "AuthFlow": "USER_PASSWORD_AUTH",
            "ClientId": config.COGNITO_CLIENT_ID,
            "AuthParameters": {
                "USERNAME": username,
                "PASSWORD": password,
                "SECRET_HASH": secret_hash(username),
            },
        },
    )
    if "AuthenticationResult" in body:
        return {"tokens": _token_set(body["AuthenticationResult"])}
    challenge = body.get("ChallengeName")
    if challenge == "NEW_PASSWORD_REQUIRED":
        return {"challenge": challenge, "session": body["Session"], "username": username}
    raise AuthError(f"Unsupported sign-in step ({challenge}). Contact operations.", 403)


def complete_new_password(username: str, session: str, new_password: str) -> TokenSet:
    username = normalize_username(username)
    body = _cognito(
        "RespondToAuthChallenge",
        {
            "ChallengeName": "NEW_PASSWORD_REQUIRED",
            "ClientId": config.COGNITO_CLIENT_ID,
            "Session": session,
            "ChallengeResponses": {
                "USERNAME": username,
                "NEW_PASSWORD": new_password,
                "SECRET_HASH": secret_hash(username),
            },
        },
    )
    if "AuthenticationResult" not in body:
        raise AuthError("Could not set the new password. Try again.", 400)
    return _token_set(body["AuthenticationResult"])


def refresh(cognito_username: str, refresh_token: str) -> TokenSet:
    # For REFRESH_TOKEN_AUTH the SECRET_HASH must use the real Cognito
    # username (the sub UUID), not the phone alias the driver typed.
    body = _cognito(
        "InitiateAuth",
        {
            "AuthFlow": "REFRESH_TOKEN_AUTH",
            "ClientId": config.COGNITO_CLIENT_ID,
            "AuthParameters": {
                "REFRESH_TOKEN": refresh_token,
                "SECRET_HASH": secret_hash(cognito_username),
            },
        },
    )
    return _token_set(body["AuthenticationResult"], refresh_token=refresh_token)


def revoke(refresh_token: str) -> None:
    """Best-effort: invalidate the refresh token on logout."""
    try:
        _cognito(
            "RevokeToken",
            {
                "Token": refresh_token,
                "ClientId": config.COGNITO_CLIENT_ID,
                "ClientSecret": config.COGNITO_CLIENT_SECRET,
            },
        )
    except AuthError:
        pass


# ---------------------------------------------------------------------------
# Token verification
# ---------------------------------------------------------------------------

@lru_cache(maxsize=4)
def _jwks_client(jwks_url: str) -> jwt.PyJWKClient:
    # PyJWKClient caches the keys and re-fetches when it sees an unknown `kid`.
    # It fetches with urllib, which on python.org macOS builds (and some slim
    # containers) has no CA bundle, so we pin certifi's bundle explicitly
    # (the same one httpx uses for the login calls).
    ssl_context = ssl.create_default_context(cafile=certifi.where())
    return jwt.PyJWKClient(jwks_url, cache_keys=True, lifespan=3600, ssl_context=ssl_context)


def get_signing_key(token: str):
    return _jwks_client(f"{issuer()}/.well-known/jwks.json").get_signing_key_from_jwt(token).key


def verify_id_token(token: str) -> dict:
    """Verify signature, issuer, audience (our client), expiry and token_use.
    Returns the claims. Raises AuthError on any failure."""
    _require_config()
    try:
        claims = jwt.decode(
            token,
            key=get_signing_key(token),
            algorithms=["RS256"],
            audience=config.COGNITO_CLIENT_ID,
            issuer=issuer(),
            options={"require": ["exp", "iat", "iss", "aud", "sub", "token_use"]},
            leeway=30,
        )
    except jwt.ExpiredSignatureError as exc:
        raise AuthError("Session expired.", 401) from exc
    except (jwt.PyJWTError, jwt.PyJWKClientError) as exc:
        raise AuthError("Invalid session.", 401) from exc

    if claims.get("token_use") != "id":
        raise AuthError("Invalid session.", 401)
    return claims


def is_coordinator(claims: dict) -> bool:
    return config.COORDINATOR_GROUP in (claims.get("cognito:groups") or [])


# ---------------------------------------------------------------------------
# FastAPI dependency
# ---------------------------------------------------------------------------

@dataclass
class Driver:
    driver_id: str
    driver_name: str
    phone: str | None
    cognito_username: str


def _token_from_request(request: Request) -> str | None:
    token = request.cookies.get(ID_COOKIE)
    if token:
        return token
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return None


def _claims_from_request(request: Request) -> dict:
    token = _token_from_request(request)
    if not token:
        raise HTTPException(status_code=401, detail="Not signed in.")
    try:
        return verify_id_token(token)
    except AuthError as exc:
        raise HTTPException(status_code=exc.status, detail=str(exc)) from exc


@dataclass
class Coordinator:
    username: str
    name: str


def current_coordinator(request: Request) -> Coordinator:
    """Members of the Cognito 'coordinators' group only."""
    claims = _claims_from_request(request)
    if not is_coordinator(claims):
        raise HTTPException(status_code=403, detail="Coordinator access only.")
    return Coordinator(
        username=claims.get("email") or claims.get("cognito:username", claims["sub"]),
        name=claims.get("name") or claims.get("email") or "coordinator",
    )


def current_driver(request: Request) -> Driver:
    """Resolve the logged-in driver or raise 401/403. The driver_id comes ONLY
    from the verified token, never from the request body or URL."""
    from app.db import get_connection
    from app.service import get_driver_profile

    claims = _claims_from_request(request)
    driver_id = claims.get("custom:driver_id")
    if not driver_id:
        raise HTTPException(status_code=403, detail="This account is not linked to a driver. Contact operations.")
    conn = get_connection()
    try:
        profile = get_driver_profile(conn, driver_id)
    finally:
        conn.close()
    if profile is None:
        raise HTTPException(status_code=403, detail="This account is not linked to a known driver.")
    if profile["driver_status"] in ("SUSPENDED", "INACTIVE"):
        raise HTTPException(status_code=403, detail="This driver account is not active. Contact operations.")

    return Driver(
        driver_id=driver_id,
        driver_name=profile["driver_name"],
        phone=claims.get("phone_number"),
        cognito_username=claims.get("cognito:username", claims["sub"]),
    )
