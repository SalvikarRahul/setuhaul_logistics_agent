"""Auth tests. Tokens are signed with a locally generated RSA key and the
JWKS lookup is monkeypatched, so no network or real Cognito is needed."""
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from app import auth, config
from app.db import get_connection
from app.tools_schema import call_tool

REGION = "ap-southeast-2"
POOL = "ap-southeast-2_TESTPOOL"
CLIENT = "test-client-id"
ISS = f"https://cognito-idp.{REGION}.amazonaws.com/{POOL}"

_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def cognito_config(monkeypatch):
    monkeypatch.setattr(config, "COGNITO_REGION", REGION)
    monkeypatch.setattr(config, "COGNITO_USER_POOL_ID", POOL)
    monkeypatch.setattr(config, "COGNITO_CLIENT_ID", CLIENT)
    monkeypatch.setattr(config, "COGNITO_CLIENT_SECRET", "test-secret")
    monkeypatch.setattr(auth, "get_signing_key", lambda token: _KEY.public_key())


def make_token(key=_KEY, **overrides) -> str:
    now = int(time.time())
    claims = {
        "sub": "11111111-2222-3333-4444-555555555555",
        "cognito:username": "11111111-2222-3333-4444-555555555555",
        "aud": CLIENT,
        "iss": ISS,
        "token_use": "id",
        "iat": now,
        "exp": now + 3600,
        "phone_number": "+919000010001",
        "custom:driver_id": "DRV001",
    }
    claims.update(overrides)
    claims = {k: v for k, v in claims.items() if v is not None}
    return jwt.encode(claims, key, algorithm="RS256")


# ---------------------------------------------------------------------------
# Token verification
# ---------------------------------------------------------------------------

def test_valid_id_token_is_accepted():
    assert auth.verify_id_token(make_token())["custom:driver_id"] == "DRV001"


@pytest.mark.parametrize(
    "overrides",
    [
        {"exp": int(time.time()) - 120},          # expired
        {"aud": "some-other-client"},              # issued for another app client
        {"iss": "https://evil.example.com/pool"},  # wrong issuer
        {"token_use": "access"},                   # access token used as ID token
    ],
)
def test_bad_tokens_are_rejected(overrides):
    with pytest.raises(auth.AuthError) as exc:
        auth.verify_id_token(make_token(**overrides))
    assert exc.value.status == 401


def test_token_signed_by_another_key_is_rejected():
    with pytest.raises(auth.AuthError):
        auth.verify_id_token(make_token(key=_OTHER_KEY))


def test_token_without_driver_id_cannot_use_driver_routes(client):
    # A valid token with no driver_id (e.g. a coordinator) verifies fine...
    assert "custom:driver_id" not in auth.verify_id_token(make_token(**{"custom:driver_id": None}))
    # ...but is refused by every driver endpoint.
    headers = {"Authorization": f"Bearer {make_token(**{'custom:driver_id': None})}"}
    assert client.get("/chat/history", headers=headers).status_code == 403


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("9000010001", "+919000010001"),
        ("+91-9000010001", "+919000010001"),
        ("+91 90000 10001", "+919000010001"),
        ("919000010001", "+919000010001"),
    ],
)
def test_normalize_phone(raw, expected):
    assert auth.normalize_phone(raw) == expected


def test_normalize_phone_rejects_garbage():
    with pytest.raises(auth.AuthError):
        auth.normalize_phone("12ab")


# ---------------------------------------------------------------------------
# HTTP layer
# ---------------------------------------------------------------------------

@pytest.fixture()
def client(db_path):
    from app import main

    for limiter in (main.login_ip_limiter, main.login_user_limiter, main.chat_limiter):
        limiter.reset()
    return TestClient(main.app)


def test_chat_requires_sign_in(client):
    assert client.get("/chat/history").status_code == 401
    assert client.post("/chat", json={"message": "hi"}).status_code == 401
    assert client.get("/auth/me").status_code == 401


def test_me_and_history_use_identity_from_token(client):
    headers = {"Authorization": f"Bearer {make_token()}"}
    me = client.get("/auth/me", headers=headers)
    assert me.status_code == 200
    assert me.json() == {"role": "driver", "driver_id": "DRV001", "driver_name": "Rajesh Kumar"}
    assert client.get("/chat/history", headers=headers).status_code == 200


def test_unknown_driver_in_token_is_forbidden(client):
    headers = {"Authorization": f"Bearer {make_token(**{'custom:driver_id': 'DRV999'})}"}
    assert client.get("/auth/me", headers=headers).status_code == 403


def test_login_sets_httponly_cookies(client, monkeypatch):
    def fake_cognito(action, payload):
        assert action == "InitiateAuth"
        assert payload["AuthParameters"]["USERNAME"] == "+919000010001"
        assert payload["AuthParameters"]["SECRET_HASH"] == auth.secret_hash("+919000010001")
        return {"AuthenticationResult": {"IdToken": make_token(), "RefreshToken": "rt", "ExpiresIn": 3600}}

    monkeypatch.setattr(auth, "_cognito", fake_cognito)
    res = client.post("/auth/login", json={"phone": "9000010001", "password": "Secret@123"})
    assert res.status_code == 200
    assert res.json()["driver_id"] == "DRV001"
    cookies = res.headers.get_list("set-cookie")
    id_cookie = next(c for c in cookies if c.startswith(f"{auth.ID_COOKIE}="))
    assert "HttpOnly" in id_cookie and "SameSite=strict" in id_cookie
    # The cookie alone is now enough to reach the chat history.
    assert client.get("/chat/history").status_code == 200


def test_wrong_password_is_401_with_generic_message(client, monkeypatch):
    def fake_cognito(action, payload):
        raise auth.AuthError(*auth._FRIENDLY_ERRORS["NotAuthorizedException"])

    monkeypatch.setattr(auth, "_cognito", fake_cognito)
    res = client.post("/auth/login", json={"phone": "9000010001", "password": "nope"})
    assert res.status_code == 401
    assert res.json()["detail"] == "Incorrect mobile number or password."


# ---------------------------------------------------------------------------
# Tool authorization: the LLM cannot act on another driver's shipment
# ---------------------------------------------------------------------------

def test_tools_refuse_other_drivers_shipment(db_path):
    conn = get_connection()
    try:
        other = conn.execute(
            "SELECT shipment_id FROM shipments WHERE driver_id != 'DRV001' LIMIT 1"
        ).fetchone()["shipment_id"]
        for tool in ("get_shipment_context", "list_feasible_slots", "get_appointment_status"):
            result = call_tool(conn, "DRV001", "THR-TEST", tool, {"shipment_id": other})
            assert result["error"] == "Forbidden", tool
    finally:
        conn.close()


def test_tools_allow_own_shipment(db_path):
    conn = get_connection()
    try:
        own = conn.execute(
            "SELECT shipment_id FROM shipments WHERE driver_id = 'DRV001' LIMIT 1"
        ).fetchone()
        if own is None:
            pytest.skip("seed data has no shipment for DRV001")
        result = call_tool(conn, "DRV001", "THR-TEST", "get_shipment_context", {"shipment_id": own["shipment_id"]})
        assert result.get("error") != "Forbidden"
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# /auth/session: always 200, refreshes server-side
# ---------------------------------------------------------------------------

def test_session_probe_is_200_when_signed_out(client):
    res = client.get("/auth/session")
    assert res.status_code == 200
    assert res.json() == {"authenticated": False}


def test_session_probe_with_valid_cookie(client):
    client.cookies.set(auth.ID_COOKIE, make_token())
    res = client.get("/auth/session")
    assert res.status_code == 200
    assert res.json() == {"authenticated": True, "role": "driver", "driver_id": "DRV001", "driver_name": "Rajesh Kumar"}


def test_session_probe_refreshes_expired_token(client, monkeypatch):
    calls = []

    def fake_cognito(action, payload):
        calls.append(payload["AuthFlow"])
        assert payload["AuthParameters"]["SECRET_HASH"] == auth.secret_hash("the-sub")
        return {"AuthenticationResult": {"IdToken": make_token(), "ExpiresIn": 3600}}

    monkeypatch.setattr(auth, "_cognito", fake_cognito)
    client.cookies.set(auth.ID_COOKIE, make_token(exp=int(time.time()) - 600))
    client.cookies.set(auth.REFRESH_COOKIE, "rt", path=auth.REFRESH_COOKIE_PATH)
    client.cookies.set(auth.USER_COOKIE, "the-sub", path=auth.REFRESH_COOKIE_PATH)
    res = client.get("/auth/session")
    assert res.json()["authenticated"] is True
    assert calls == ["REFRESH_TOKEN_AUTH"]
