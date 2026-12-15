import pytest

from app.core.security import token_hash
from app.db.models import MODELS, Party, Session

from .conftest import db_call, login, result, rpc


def test_registration_verification_login_and_revocation(client):
    code = result(rpc(client, "email.sendCode", {"email": "new@example.com"}, True))["devCode"]
    payload = dict(
        email="new@example.com",
        password="Strong-password-123",
        code=code,
        userType="CARGO_OWNER",
        firstName="New",
        lastName="Owner",
        phone="0821234567",
        province="GP",
    )
    ident = result(rpc(client, "parties.register", payload, True))["id"]
    assert (
        rpc(
            client, "parties.register", {**payload, "email": "second@example.com"}, True
        ).status_code
        == 400
    )
    r = rpc(
        client, "auth.login", {"email": payload["email"], "password": payload["password"]}, True
    )
    party = result(r)
    assert "HttpOnly" in r.headers["set-cookie"]
    assert party["id"] == ident and party["role"] == "FREIGHT_OWNER"

    def verify_database(db):
        assert db.get(Party, ident).password_hash.startswith("$argon2")
        assert db.get(Session, token_hash(client.cookies["tamp_session"]))

    db_call(verify_database)
    assert result(rpc(client, "auth.me"))["id"] == ident
    result(rpc(client, "auth.logout", {}, True))
    assert result(rpc(client, "auth.me")) is None


def test_owner_operator_registration_creates_and_assigns_single_truck(client):
    code = result(rpc(client, "email.sendCode", {"email": "operator@example.com"}, True))["devCode"]
    ident = result(
        rpc(
            client,
            "parties.register",
            {
                "email": "operator@example.com",
                "password": "Strong-password-123",
                "code": code,
                "userType": "DRIVER",
                "firstName": "Owner",
                "lastName": "Operator",
                "phone": "0821234567",
                "province": "GP",
                "driver": {
                    "vehicleClasses": ["HEAVY"],
                    "licenceCode": "EC",
                    "prdp": True,
                    "workType": "OWNER",
                    "truck": {
                        "registration": "aa 11 bb gp",
                        "bodyType": "TAUTLINER",
                        "capacityT": 30,
                    },
                },
            },
            True,
        )
    )["id"]

    def verify_database(db):
        user = db.get(Party, ident)
        truck = db.get(MODELS["trucks"], user.data["ownerOperatorTruckId"])
        assert user.data["ownerOperator"] is True
        assert truck.data["registration"] == "AA 11 BB GP"
        assert truck.data["transporterId"] == ident
        assert truck.data["driverId"] == ident
        assert truck.data["status"] == "OFFLINE"
        return dict(truck.data)

    truck = db_call(verify_database)
    truck.update(licenceNumber="TEST123", licenceExpiry="2099-01-01", model="FH12")
    delta = {"upserts": {"trucks": [truck]}, "deleteIds": {}}
    result(rpc(client, "snapshot.sync", delta, True))
    assert db_call(lambda db: db.get(MODELS["trucks"], truck["id"]).data["model"]) == "FH12"
    truck["status"] = "AVAILABLE"
    assert rpc(client, "snapshot.sync", delta, True).status_code == 403


def test_csrf_roles_methods_and_input_validation(client, accounts):
    login(client, "owner")
    assert (
        client.post(
            "/api/trpc/auth.logout?batch=1",
            json={"0": {"json": {}}},
            headers={"X-TAMP-Request": ""},
        ).status_code
        == 403
    )
    assert (
        client.post(
            "/api/trpc/auth.logout?batch=1",
            json={"0": {"json": {}}},
            headers={"Origin": "https://evil.example"},
        ).status_code
        == 403
    )
    assert (
        rpc(
            client,
            "parties.setVerification",
            {"partyId": accounts["other"]["id"], "status": "VERIFIED"},
            True,
        ).status_code
        == 403
    )
    assert rpc(client, "auth.updateProfile", {"role": "ADMIN"}, True).status_code == 400
    assert rpc(client, "auth.logout").status_code == 405
    assert rpc(client, "unknown.operation").status_code == 404
    assert client.get("/openapi.json").status_code == 200


def test_password_reset_invalidates_all_sessions(client, accounts):
    login(client, "owner")
    cookie = client.cookies["tamp_session"]
    code = result(rpc(client, "auth.requestPasswordReset", {"email": "owner@example.com"}, True))[
        "devCode"
    ]
    result(
        rpc(
            client,
            "auth.resetPassword",
            {"email": "owner@example.com", "code": code, "newPassword": "Replacement-password-123"},
            True,
        )
    )
    assert result(rpc(client, "auth.me")) is None
    assert (
        rpc(
            client,
            "auth.login",
            {"email": "owner@example.com", "password": "Testing-password-123"},
            True,
        ).status_code
        == 401
    )
    result(
        rpc(
            client,
            "auth.login",
            {"email": "owner@example.com", "password": "Replacement-password-123"},
            True,
        )
    )
    assert client.cookies["tamp_session"] != cookie


def test_admin_mfa_and_session_inventory(client, accounts):
    from app.core.config import settings

    previous = settings.admin_mfa_required
    settings.admin_mfa_required = True
    try:
        challenge = result(
            rpc(
                client,
                "auth.login",
                {"email": "admin@example.com", "password": "Testing-password-123"},
                True,
            )
        )
        assert challenge["mfaRequired"] is True
        assert result(rpc(client, "auth.me")) is None
        party = result(
            rpc(
                client,
                "auth.verifyMfa",
                {"email": "admin@example.com", "code": challenge["devCode"]},
                True,
            )
        )
        assert party["role"] == "ADMIN"
        sessions = result(rpc(client, "auth.sessions"))
        assert len(sessions) == 1 and sessions[0]["current"] is True
        assert sessions[0]["createdAt"] and sessions[0]["lastSeenAt"]
    finally:
        settings.admin_mfa_required = previous


def test_otp_attempts_persist(client):
    code = result(rpc(client, "email.sendCode", {"email": "new@example.com"}, True))["devCode"]
    data = dict(
        email="new@example.com",
        password="Strong-password-123",
        code="999999" if code != "999999" else "888888",
        userType="CARGO_OWNER",
        firstName="New",
        lastName="Owner",
        phone="0821234567",
        province="GP",
    )
    for _ in range(5):
        assert rpc(client, "parties.register", data, True).status_code == 400
    assert rpc(client, "parties.register", {**data, "code": code}, True).status_code == 400


def test_batch_and_direct_api(client, accounts):
    login(client, "owner")
    r = client.get("/api/trpc/auth.me,notifications.unreadCount?batch=1")
    assert r.status_code == 200 and len(r.json()) == 2
    r = client.post("/api/v1/auth/updateProfile", json={"contactName": "Updated"})
    assert r.status_code == 200 and r.json()["contactName"] == "Updated"


def test_bootstrap_local_email_is_login_only():
    from pydantic import ValidationError

    from app.schemas.auth import Login, Register

    Login(email="tamp-admin@tamp.local", password="password")
    with pytest.raises(ValidationError):
        Register(
            email="new-user@tamp.local",
            password="Strong-password-123",
            code="123456",
            userType="CARGO_OWNER",
            firstName="New",
            lastName="User",
            phone="0821234567",
            province="GP",
        )


def test_express_approval_without_phone_requires_documents(client, accounts, monkeypatch):
    ident = accounts["carrier"]["id"]
    monkeypatch.setattr("app.services.email.send_account_verified", lambda *_: None)

    def prepare(db, approved):
        user = db.get(Party, ident)
        user.data = {**user.data, "transporterType": "Individual", "phone": "",
                     "province": "GP", "verification": "PENDING"}
        labels = ["Identity document", "Proof of address", "Bank confirmation",
                  "Operating licence", "Roadworthy certificate", "Insurance certificate"]
        user.onboarding = {"documents": [
            {"label": label, "url": "/test/file", "reviewStatus": "APPROVED"}
            for label in labels
        ] if approved else []}

    db_call(lambda db: prepare(db, False))
    login(client, "admin")
    payload = {"partyId": ident, "status": "VERIFIED"}
    assert rpc(client, "parties.setVerification", payload, True).status_code == 409
    db_call(lambda db: prepare(db, True))
    result(rpc(client, "parties.setVerification", payload, True))
