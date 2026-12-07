from uuid import uuid4

from sqlalchemy import select

from app.db.models import MODELS, OrganisationMembership, Party

from .conftest import db_call, login

URL = "/api/v1/freight-contracts"


def terms():
    return {
        "title": "Manganese transport programme",
        "origin": {"label": "Kuruman mine", "province": "NC", "lat": -27.45, "lng": 23.43},
        "destination": {"label": "Durban terminal", "province": "KZN", "lat": -29.87, "lng": 31.02},
        "cargoType": "BULK_DRY",
        "bodyTypes": ["SIDE_TIPPER"],
        "requiredVehicles": 20,
        "loadsPerWeek": 60,
        "startsOn": "2027-01-01",
        "endsOn": "2027-06-30",
        "weekdays": [0, 2, 4],
        "pickupTime": "08:00",
        "rateAmount": "1100.00",
        "rateBasis": "PER_TON",
        "vat": "incl",
        "paymentTerms": "Monthly, against signed delivery records",
        "instructions": "Induction required",
    }


def create(client):
    login(client, "owner")
    response = client.post(URL, json={**terms(), "requestId": str(uuid4())})
    assert response.status_code == 200, response.text
    return response.json()


def test_contract_creation_retry_edit_revision_archive_and_no_operational_side_effects(
    client, accounts
):
    login(client, "owner")
    body = {**terms(), "requestId": str(uuid4())}
    first = client.post(URL, json=body)
    assert first.status_code == 200, first.text
    record = first.json()
    assert record["status"] == "DRAFT" and record["revision"] == 1
    assert record["rateAmount"] == "1100.00"
    assert client.post(URL, json=body).json()["id"] == record["id"]
    assert client.post(URL, json={**body, "title": "Different"}).status_code == 409
    update = {**terms(), "revision": 1, "requiredVehicles": 18}
    changed = client.put(URL + "/" + record["id"], json=update)
    assert changed.status_code == 200, changed.text
    assert changed.json()["revision"] == 2 and changed.json()["requiredVehicles"] == 18
    assert client.put(URL + "/" + record["id"], json=update).status_code == 409
    assert (
        client.post(
            URL + "/" + record["id"] + "/archive",
            json={"revision": 2, "reason": "Programme postponed"},
        ).json()["status"]
        == "ARCHIVED"
    )
    assert client.put(URL + "/" + record["id"], json={**update, "revision": 3}).status_code == 409
    detail = client.get(URL + "/" + record["id"]).json()
    assert [e["event"] for e in detail["history"]] == ["CREATED", "UPDATED", "ARCHIVED"]
    assert detail["history"][-1]["reason"] == "Programme postponed"
    assert db_call(lambda db: len(list(db.scalars(select(MODELS["loads"]))))) == 0
    assert db_call(lambda db: len(list(db.scalars(select(MODELS["reservations"]))))) == 0


def test_contract_isolation_roles_permissions_and_read_only_verification(client, accounts):
    record = create(client)
    login(client, "other")
    assert client.get(URL).json()["total"] == 0
    assert client.get(URL + "/" + record["id"]).status_code == 404
    assert client.put(URL + "/" + record["id"], json={**terms(), "revision": 1}).status_code == 404
    for who in ("driver", "carrier"):
        login(client, who)
        assert client.get(URL).status_code == 403
        assert client.post(URL, json={**terms(), "requestId": str(uuid4())}).status_code == 403
    login(client, "owner")

    def pending(db):
        p = db.get(Party, accounts["owner"]["id"])
        p.data = {**p.data, "verification": "PENDING"}

    db_call(pending)
    assert client.get(URL).status_code == 200
    assert client.put(URL + "/" + record["id"], json={**terms(), "revision": 1}).status_code == 403


def test_contract_validation_search_pagination_and_server_owned_fields(client, accounts):
    record = create(client)
    for field, value in [
        ("endsOn", "2026-01-01"),
        ("startsOn", "20234-09-00"),
        ("weekdays", [7]),
        ("weekdays", [0, 0]),
        ("weekdays", [True]),
        ("requiredVehicles", 0),
        ("requiredVehicles", True),
        ("driversPerTruck", 0),
        ("driversPerTruck", 1.5),
        ("driversPerTruck", True),
        ("driversPerTruck", 101),
        ("rateAmount", "0"),
        ("rateAmount", "1.234"),
        ("bodyTypes", ["TANKER"]),
        ("pickupTime", "25:00"),
        ("title", "   "),
        ("paymentTerms", "  "),
        ("organisationId", "another-company"),
        ("status", "CONFIRMED"),
    ]:
        response = client.post(URL, json={**terms(), "requestId": str(uuid4()), field: value})
        assert response.status_code == 400, (field, response.text)
    result = client.get(URL, params={"q": "Manganese", "limit": 1}).json()
    assert result["total"] == 1 and result["items"][0]["id"] == record["id"]
    assert "history" not in result["items"][0]
    assert client.get(URL, params={"q": "%"}).json()["total"] == 0
    assert client.get(URL, params={"offset": 1}).json()["items"] == []
    assert client.get(URL, params={"status": "ARCHIVED"}).json()["total"] == 0
    assert client.get(URL, params={"limit": 1000}).status_code == 400


def test_contract_membership_revocation_and_denied_permission(client, accounts):
    record = create(client)
    from app.core.security import new_id, now
    from app.db.models import UserPermissionOverride

    def deny(db):
        membership = db.scalar(
            select(OrganisationMembership).where(
                OrganisationMembership.user_id == accounts["owner"]["id"],
                OrganisationMembership.is_primary.is_(True),
            )
        )
        db.add(
            UserPermissionOverride(
                id=new_id("PO"),
                user_id=accounts["owner"]["id"],
                organisation_id=membership.organisation_id,
                permission_code="loads.manage",
                enabled=False,
                updated_at=now(),
            )
        )

    db_call(deny)
    assert client.put(URL + "/" + record["id"], json={**terms(), "revision": 1}).status_code == 403
    assert client.get(URL + "/" + record["id"]).status_code == 200

    def permit(db):
        db.scalar(
            select(UserPermissionOverride).where(
                UserPermissionOverride.user_id == accounts["owner"]["id"]
            )
        ).enabled = True

    db_call(permit)

    def revoke(db):
        for membership in db.scalars(
            select(OrganisationMembership).where(
                OrganisationMembership.user_id == accounts["owner"]["id"]
            )
        ):
            membership.status = "INACTIVE"

    db_call(revoke)
    assert client.put(URL + "/" + record["id"], json={**terms(), "revision": 1}).status_code == 403

    assert client.get(URL + "/" + record["id"]).status_code == 403


def test_driver_requirement_defaults_persists_and_supports_legacy_drafts(client, accounts):
    record = create(client)
    assert record["driversPerTruck"] == 1
    updated = client.put(
        URL + "/" + record["id"], json={**terms(), "revision": 1, "driversPerTruck": 2}
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["driversPerTruck"] == 2
    assert client.get(URL + "/" + record["id"]).json()["driversPerTruck"] == 2
    from app.db.models import FreightContract

    def legacy(db):
        row = db.get(FreightContract, record["id"])
        row.data = {key: val for key, val in row.data.items() if key != "driversPerTruck"}

    db_call(legacy)
    assert client.get(URL + "/" + record["id"]).json()["driversPerTruck"] == 1


def test_contract_matching_uses_engine_schedule_and_tenant_scope(client, accounts, monkeypatch):
    from types import SimpleNamespace

    from app.services import records

    record = create(client)
    truck = {
        "id": "contract-truck",
        "transporterId": accounts["carrier"]["id"],
        "registration": "TEST GP",
        "bodyType": "SIDE_TIPPER",
        "payloadCapacityKg": 30000,
        "currentLocation": terms()["origin"],
        "availableFrom": "2027-01-01T00:00:00+02:00",
        "availableTo": "2027-07-01T00:00:00+02:00",
        "licenceNumber": "123",
        "licenceExpiry": "2028-01-01",
        "vehicleVerification": "VERIFIED",
        "documents": ["a", "b", "c"],
        "status": "AVAILABLE",
        "preferredLanes": [],
    }
    original = records.rows
    monkeypatch.setattr(
        records,
        "rows",
        lambda db, kind: [SimpleNamespace(data=truck)] if kind == "trucks" else original(db, kind),
    )
    url = URL + "/" + record["id"] + "/recommendations"
    response = client.post(url, json={"weightKg": 25000})
    assert response.status_code == 200, response.text
    assert response.json()["covered"] == 1
    assert response.json()["serviceDates"] > 1
    truck["availableTo"] = "2027-01-05T00:00:00+02:00"
    response = client.post(url, json={"weightKg": 25000})
    assert response.json()["covered"] == 0
    assert response.json()["excluded"]
    assert client.post(url, json={"weightKg": 0}).status_code == 400
    login(client, "other")
    assert client.post(url, json={"weightKg": 25000}).status_code == 404
