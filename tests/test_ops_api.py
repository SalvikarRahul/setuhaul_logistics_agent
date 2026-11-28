"""Coordinator console API: role checks, rate limits, and the main workflows."""
import pytest
from fastapi.testclient import TestClient

from tests.test_auth import make_token  # also installs the Cognito config + fake JWKS (autouse)
from tests.test_auth import cognito_config  # noqa: F401
from tests.test_scheduler import _squeeze_jaipur_standard_capacity


@pytest.fixture()
def client(db_path):
    from app import main

    for limiter in (main.login_ip_limiter, main.login_user_limiter, main.chat_limiter):
        limiter.reset()
    return TestClient(main.app)


def coord_headers():
    token = make_token(**{"custom:driver_id": None, "cognito:groups": ["coordinators"],
                          "email": "ops@setuhaul.test", "name": "Ops Lead"})
    return {"Authorization": f"Bearer {token}"}


def driver_headers():
    return {"Authorization": f"Bearer {make_token()}"}


def test_ops_requires_coordinator_group(client):
    assert client.get("/ops/at-risk").status_code == 401
    assert client.get("/ops/at-risk", headers=driver_headers()).status_code == 403
    assert client.get("/ops/at-risk", headers=coord_headers()).status_code == 200


def test_coordinator_cannot_use_driver_chat(client):
    assert client.get("/chat/history", headers=coord_headers()).status_code == 403


def test_session_reports_coordinator_role(client):
    client.cookies.set("sh_id", coord_headers()["Authorization"].split()[1])
    body = client.get("/auth/session").json()
    assert body["authenticated"] and body["role"] == "coordinator" and body["name"] == "Ops Lead"


def test_at_risk_includes_suggestions_and_notify_works(client):
    items = client.get("/ops/at-risk", params={"facility_id": "FAC-JAI-01"}, headers=coord_headers()).json()
    shp = next(i for i in items if i["shipment_id"] == "SHP1006")
    assert shp["suggestions"] and not shp["driver_notified"]
    res = client.post("/ops/shipments/SHP1006/notify", headers=coord_headers()).json()
    assert res["notified"]
    items = client.get("/ops/at-risk", headers=coord_headers()).json()
    assert next(i for i in items if i["shipment_id"] == "SHP1006")["driver_notified"]


def test_plan_and_book(client):
    plan = client.get("/ops/facilities/FAC-JAI-01/plan", headers=coord_headers()).json()
    assert "metrics" in plan["plan"] and "metrics" in plan["baseline"]
    first = plan["plan"]["assignments"][0]
    res = client.post("/ops/book", json={"shipment_id": first["shipment_id"], "slot_id": first["slot_id"]},
                      headers=coord_headers())
    assert res.status_code == 200 and res.json()["appointment_status"] == "PENDING_CONFIRMATION"
    # booking an incompatible slot is a clean 409, not a 500
    bad = client.post("/ops/book", json={"shipment_id": "SHP1016", "slot_id": "SLOT-JAI-004"}, headers=coord_headers())
    assert bad.status_code == 409


def test_swap_proposal_approval_flow(client, db_path):
    from app.db import get_connection
    c = get_connection()
    _squeeze_jaipur_standard_capacity(c)
    c.close()
    prop = client.post("/ops/shipments/SHP1006/swap-proposal", headers=coord_headers()).json()
    assert prop["proposed"]
    pending = client.get("/ops/proposals", headers=coord_headers()).json()
    assert [p["proposal_id"] for p in pending] == [prop["proposal_id"]]
    ok = client.post(f"/ops/proposals/{prop['proposal_id']}/approve", json={"note": "urgent pharma"},
                     headers=coord_headers()).json()
    assert ok["proposal_status"] == "APPROVED"
    again = client.post(f"/ops/proposals/{prop['proposal_id']}/approve", json={}, headers=coord_headers())
    assert again.status_code == 409


def test_login_is_rate_limited(client, monkeypatch):
    from app import auth

    def wrong(action, payload):
        raise auth.AuthError("Incorrect mobile number or password.", 401)

    monkeypatch.setattr(auth, "_cognito", wrong)
    codes = [client.post("/auth/login", json={"phone": "9000010001", "password": "x"}).status_code for _ in range(7)]
    assert codes[:5] == [401] * 5 and codes[5] == 429   # 5 attempts per number per 5 min


def test_chat_message_size_is_limited(client):
    res = client.post("/chat", json={"message": "x" * 5000}, headers=driver_headers())
    assert res.status_code == 422
