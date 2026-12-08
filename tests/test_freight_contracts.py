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


def test_publish_contract_generates_existing_marketplace_loads_once_and_pauses(
    client, accounts, monkeypatch
):
    from datetime import datetime, timezone

    from app.schemas.domain import Load
    from app.services import freight_contracts
    from app.services.records import rows

    monkeypatch.setattr(
        freight_contracts, "now", lambda: datetime(2027, 1, 4, 0, tzinfo=timezone.utc)
    )
    record = create(client)
    url = URL + "/" + record["id"]
    payload = {"revision": 1, "weightKg": 25000, "pickupWindowHours": 6, "deliveryHours": 24}
    response = client.post(url + "/publish", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "PUBLISHED"
    assert client.post(url + "/publish", json=payload).status_code == 200
    jobs = client.get(url + "/operations").json()
    assert len(jobs["jobs"]) == 3
    assert jobs["weeks"][0]["posted"] == 60
    loads = db_call(lambda db: [dict(item.data) for item in rows(db, "loads")])
    assert len(loads) == 3
    for load in loads:
        Load.model_validate(load)
        assert load["trucksRequired"] == 20
        assert load["offeredRate"]["amount"] == 27500
        assert load["requiredBodyTypes"] == ["SIDE_TIPPER"]
    assert db_call(lambda db: freight_contracts.materialize_contract_loads(db)) == 0
    assert client.put(url, json={**terms(), "revision": 2}).status_code == 409
    paused = client.post(url + "/pause", json={"revision": 2, "reason": "Shutdown"})
    assert paused.status_code == 200 and paused.json()["status"] == "PAUSED"
    monkeypatch.setattr(
        freight_contracts, "now", lambda: datetime(2027, 1, 11, 0, tzinfo=timezone.utc)
    )
    assert db_call(lambda db: freight_contracts.materialize_contract_loads(db)) == 0
    resumed = client.post(url + "/publish", json={**payload, "revision": 3})
    assert resumed.status_code == 200, resumed.text
    assert len(client.get(url + "/operations").json()["jobs"]) == 6
    login(client, "other")
    assert client.get(url + "/operations").status_code == 404
    assert client.post(url + "/publish", json=payload).status_code == 404


def test_publish_checks_weekly_departures_and_counts_trucks_independently(
    client, accounts, monkeypatch
):
    from datetime import datetime, timezone

    from app.services import freight_contracts

    monkeypatch.setattr(
        freight_contracts, "now", lambda: datetime(2027, 1, 4, 0, tzinfo=timezone.utc)
    )
    record = create(client)
    url = URL + "/" + record["id"]
    payload = {"revision": 1, "weightKg": 25000}
    assert client.post(url + "/publish", json={**payload, "deliveryHours": 1}).status_code == 400
    changed = client.put(url, json={**terms(), "revision": 1, "loadsPerWeek": 61})
    assert changed.status_code == 200
    assert client.post(url + "/publish", json={**payload, "revision": 2}).status_code == 400
    client.put(url, json={**terms(), "revision": 2})
    published = client.post(url + "/publish", json={**payload, "revision": 3})
    assert published.status_code == 200, published.text
    job = client.get(url + "/operations").json()["jobs"][0]

    from types import SimpleNamespace

    from app.services import records

    original_rows = records.rows
    monkeypatch.setattr(
        records,
        "rows",
        lambda db, kind: (
            [
                SimpleNamespace(data={"loadId": job["id"], "status": "DELIVERED"}),
                SimpleNamespace(data={"loadId": job["id"], "status": "SCHEDULED"}),
            ]
            if kind == "trips"
            else original_rows(db, kind)
        ),
    )
    result = client.get(url + "/operations").json()
    assert result["jobs"][0]["completed"] == 1
    assert result["jobs"][0]["trucksRequired"] == 20
    assert result["weeks"][0]["completed"] == 1


def test_published_contract_enters_existing_matching_engine(client, accounts, monkeypatch):
    from datetime import datetime, timezone

    from app.services import freight_contracts
    from app.services.records import rows

    from .conftest import result
    from .test_workflow import fixtures, sync

    _, truck, _ = fixtures(accounts)
    truck.update(
        bodyType="SIDE_TIPPER",
        currentLocation=terms()["origin"],
        payloadCapacityKg=30000,
        availableFrom="2027-01-01T00:00:00+02:00",
        availableTo="2027-07-01T00:00:00+02:00",
        licenceExpiry="2028-01-01",
    )
    login(client, "carrier")
    result(sync(client, trucks=[truck]))

    def approve(db):
        posting = rows(db, "trucks")[0]
        vehicle = rows(db, "vehicles")[0]
        vehicle.data = {**vehicle.data, "verification": "VERIFIED"}
        posting.data = {**posting.data, "vehicleVerification": "VERIFIED"}

    db_call(approve)
    monkeypatch.setattr(
        freight_contracts, "now", lambda: datetime(2027, 1, 4, 0, tzinfo=timezone.utc)
    )
    record = create(client)
    response = client.post(
        URL + "/" + record["id"] + "/publish", json={"revision": 1, "weightKg": 25000}
    )
    assert response.status_code == 200, response.text
    matches = db_call(lambda db: [dict(item.data) for item in rows(db, "matches")])
    assert len(matches) == 3
    assert all(
        item["truckPostingId"] == truck["id"] and item["status"] == "SUGGESTED" for item in matches
    )
