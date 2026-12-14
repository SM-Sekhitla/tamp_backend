import pytest
from pydantic import ValidationError

from app.schemas.domain import Truck
from app.services.matching import score

from .conftest import login, result, rpc
from .test_workflow import fixtures, sync

SETTINGS = dict(
    mode="MARKET",
    serviceRadiusKm=30,
    minimumCharge=250,
    ratePerKm=12,
    helpers=1,
    loadingAssistance=True,
    covered=True,
    immediate=True,
    scheduled=True,
    selfDrive=True,
    category="MEDIUM_TRUCK",
)


def test_market_channels(accounts):
    load, truck, _ = fixtures(accounts)
    parties = (accounts["carrier"], accounts["owner"])
    for mode in ("MARKET", "BOTH", "OFF"):
        truck["market"] = dict(SETTINGS, mode=mode)
        Truck.model_validate(truck)
        assert score(load, truck, *parties)["passed"] == (mode != "MARKET")
    for bad in [
        dict(serviceRadiusKm=0),
        dict(ratePerKm=-1),
        dict(immediate=False, scheduled=False),
        dict(minimumCharge=0, ratePerKm=0),
        dict(loadingAssistance=False),
    ]:
        with pytest.raises(ValidationError):
            Truck.model_validate({**truck, "market": {**SETTINGS, **bad}})


def individual(db, owner, kind="Individual"):
    from app.db.models import User

    user = db.get(User, owner)
    user.data = {**user.data, "transporterType": kind}


def test_local_vehicle_roundtrip(client, accounts):
    from .conftest import db_call

    db_call(lambda db: individual(db, accounts["carrier"]["id"]))
    login(client, "carrier")
    _, truck, _ = fixtures(accounts)
    truck.update(documents=[], payloadCapacityKg=850)
    truck.pop("driverId", None)
    for body in ("BAKKIE", "PANEL_VAN", "MINI_TRUCK"):
        truck.update(bodyType=body, market=dict(SETTINGS, category=body))
        result(sync(client, trucks=[truck]))
        saved = result(rpc(client, "snapshot.load"))["trucks"][0]
        assert saved["bodyType"] == body and saved["market"] == truck["market"]
        with pytest.raises(ValidationError):
            Truck.model_validate({**truck, "market": dict(truck["market"], mode="BOTH")})


def test_guest_search(client, accounts, monkeypatch):
    from app.core.config import settings
    from app.services.records import put

    from .conftest import db_call
    from .test_workflow import DEST, PLACE

    monkeypatch.setattr(settings, "routing_provider", "local")
    _, truck, _ = fixtures(accounts)
    truck.update(
        vehicleId="VH-market",
        bodyType="BAKKIE",
        payloadCapacityKg=850,
        market=dict(SETTINGS, category="BAKKIE"),
        availableFrom="2025-01-01T00:00:00Z",
    )
    truck.pop("driverId", None)
    owner = truck["transporterId"]
    db_call(lambda db: individual(db, owner))

    def seed(db):
        put(
            db,
            "vehicles",
            dict(id="VH-market", ownerId=owner, verification="VERIFIED", status="ACTIVE"),
            owner,
        )
        put(db, "trucks", truck, owner)

    db_call(seed)
    query = dict(
        origin={k: PLACE[k] for k in ("lat", "lng")},
        destination={k: DEST[k] for k in ("lat", "lng")},
        category="ANY",
    )

    def search(**changes):
        r = client.post("/api/v1/market/search", json={**query, **changes})
        assert r.status_code == 200, r.text
        return r.json()["vehicles"]

    db_call(lambda db: individual(db, owner, "Company"))
    assert not search()
    db_call(lambda db: individual(db, owner))
    for changes in [
        dict(payloadCapacityKg=25000),
        dict(market=dict(SETTINGS, category="HEAVY_TRUCK")),
        dict(market=dict(SETTINGS, category="BAKKIE", selfDrive=False)),
    ]:
        db_call(lambda db: put(db, "trucks", {**truck, **changes}, owner))
        assert not search()
    db_call(seed)
    assert not search(weightKg=851)
    assert not search(category="MINI_TRUCK")
    assert not search(origin=query["destination"], destination=query["origin"])
    matches = search(weightKg=850, assistance=True)
    assert len(matches) == 1
    assert set(matches[0]) == {
        "provider",
        "category",
        "pickupBandKm",
        "payloadKg",
        "volumeM3",
        "covered",
        "assistance",
        "helpers",
        "listing",
        "providerGroup",
        "score",
        "breakdown",
        "rating",
        "estimateZar",
    }
    for status in ("RESERVED", "ON_TRIP", "OFFLINE"):
        db_call(lambda db: put(db, "trucks", {**truck, "status": status}, owner))
        assert not search()
    db_call(seed)
    assert matches[0]["estimateZar"] >= 250
    assert matches[0]["breakdown"]["suitability"] == 25
    assert not search(volumeM3=9999)


def test_market_admin(client, accounts):
    from app.db.models import User

    from .conftest import db_call

    url = "/api/v1/admin/market-matching-config"
    login(client, "admin")
    assert client.get(url).status_code == 403

    def promote(db):
        user = db.get(User, accounts["admin"]["id"])
        user.data = dict(user.data, role="system_super_user")

    db_call(promote)
    freight = client.get("/api/v1/admin/matching-config").json()
    config = client.get(url).json()
    headers = {"X-TAMP-Request": "1"}
    config["weights"]["price"] = 25
    assert client.put(url, json=config, headers=headers).status_code in (400, 422)
    config["weights"]["rating"] = 0
    response = client.put(url, json=config, headers=headers)
    assert response.status_code == 200, response.text
    assert client.get(url).json() == config
    assert client.get("/api/v1/admin/matching-config").json() == freight


def test_market_ranking():
    from types import SimpleNamespace

    from app.services.market_matching import DEFAULT, Weights, rank

    def compare(rules):
        vehicles = [
            dict(provider="Local", pickupBandKm=5, estimateZar=600, rating=5, slack=60),
            dict(provider="Budget", pickupBandKm=30, estimateZar=300, rating=None, slack=10),
        ]
        return rank(vehicles, rules, SimpleNamespace(weightKg=None, volumeM3=None))

    assert compare(DEFAULT)[0]["provider"] == "Local"
    price = Weights(proximity=0, suitability=0, timing=0, price=100, rating=0)
    ranked = compare(DEFAULT.model_copy(update=dict(weights=price, minimumScore=75)))
    assert len(ranked) == 1 and ranked[0]["provider"] == "Budget"


@pytest.mark.parametrize("cancel", [False, "customer", "driver", 30000, 10000])
def test_negotiation(client, accounts, monkeypatch, cancel):
    import json

    from app.core.config import settings
    from app.services.records import put

    from .conftest import db_call
    from .test_workflow import DEST, PLACE

    monkeypatch.setattr(settings, "routing_provider", "local")
    monkeypatch.setattr(settings, "platform_commission_rate", 0.1)
    _, truck, _ = fixtures(accounts)

    def seed(db):
        from app.controllers.auth import create_party

        second = create_party(
            db, "second-driver@example.com", "Testing-password-123", "TRANSPORTER", "Other", "Other"
        )
        second.data = {**second.data, "verification": "VERIFIED"}
        truck.pop("driverId", None)
        for index, owner in enumerate([accounts["carrier"]["id"], second.id]):
            individual(db, owner)
            vehicle = f"VH-market{index}"
            put(
                db,
                "vehicles",
                dict(id=vehicle, ownerId=owner, verification="VERIFIED", status="ACTIVE"),
                owner,
            )
            put(
                db,
                "trucks",
                dict(
                    truck,
                    id=f"TR-market{index}",
                    transporterId=owner,
                    vehicleId=vehicle,
                    market=SETTINGS,
                    payloadCapacityKg=4000,
                    availableFrom="2025-01-01T00:00:00Z",
                ),
                owner,
            )

    db_call(seed)
    api = "/api/v1/market/"
    query = dict(
        origin={k: PLACE[k] for k in ("lat", "lng")},
        destination={k: DEST[k] for k in ("lat", "lng")},
        category="ANY",
    )
    choices = client.post(api + "search", json=query).json()["vehicles"]
    contact = {"email": "test@example.com"}
    code = client.post(api + "sendcode", json=contact).json()["devCode"]
    data = dict(
        **contact,
        code=code,
        search=query,
        name="Guest",
        listings=[v["listing"] for v in choices],
        pickupLabel="Origin",
        deliveryLabel="Destination",
        price=23000,
    )

    def create(payload):
        return client.post(api + "requests", data={"payload": json.dumps(payload)})

    assert create(dict(data, code="999999" if code != "999999" else "000000")).status_code == 400
    response = create(data)
    assert response.status_code == 200, response.text
    assert create(data).status_code == 400
    ref, token = response.json()["link"].split(".")
    path = api + "requests/" + ref
    headers = {"X-Market-Key": token}
    assert client.get(path, headers={"X-Market-Key": "invalid"}).status_code == 403
    login(client, "carrier")
    (offer,) = client.get(api + "inbox").json()[0]["offers"]
    assert offer["history"][0]["price"] == 23000
    counter = dict(action="counter", listing=offer["vehicle"]["listing"], version=1, price=30000)
    assert client.post(path, json=counter).status_code == 200
    assert client.post(path, json=counter).status_code == 409
    accept = dict(counter, version=2, action="accept")
    response = client.post(path, json=accept, headers=headers)
    assert response.status_code == 200, response.text
    assert sorted(o["state"] for o in response.json()["offers"]) == ["AGREED", "CLOSED"]
    assert client.post(path, json=accept, headers=headers).status_code == 409

    from app.db.models import MODELS

    def status():
        return db_call(lambda db: db.get(MODELS["trucks"], "TR-market0").data["status"])

    def action(value, guest=False, **kwargs):
        return client.post(
            path + "/trip", json=dict(action=value, **kwargs), headers=headers if guest else {}
        )

    assert status() == "RESERVED"
    assert client.get(path, headers=headers).json()["booking"]["customer"] == "Guest"
    assert client.get(api + "inbox").json()[0]["booking"]["customer"] == "Guest"
    assert len(client.post(api + "search", json=query).json()["vehicles"]) == 1
    assert action("TO_PICKUP", True).status_code == 403
    assert action("TO_PICKUP").status_code == 200
    assert status() == "ON_TRIP"
    assert action("TO_PICKUP").status_code == 409
    assert action("GPS", position=query["origin"]).status_code == 200
    assert client.get(path, headers=headers).json()["booking"]["position"]["lat"] == PLACE["lat"]
    if cancel in ("customer", "driver"):
        assert action("CANCELLED", True).status_code == 400
        assert (
            action("CANCELLED", cancel == "customer", reason="Schedule changed").status_code == 200
        )
        assert status() == "AVAILABLE"
        assert action("AT_PICKUP").status_code == 409
        assert not client.get(path, headers=headers).json()["booking"]["invoice"]
        return
    monkeypatch.setattr(settings, "market_eft_instructions", "Test bank")
    monkeypatch.setattr(settings, "platform_commission_rate", 0.22)
    for step in ("AT_PICKUP", "LOADED", "IN_TRANSIT", "AT_DELIVERY"):
        assert action(step).status_code == 200
    assert action("CANCELLED", True).status_code == 409
    assert "testCode" not in client.get(api + "inbox").json()[0]["booking"]
    otp = client.get(path, headers=headers).json()["booking"]["testCode"]
    assert action("DELIVERED", code="000000" if otp != "000000" else "111111").status_code == 400
    assert status() == "ON_TRIP"
    assert action("DELIVERED", code=otp).status_code == 200
    assert status() == "AVAILABLE"
    assert action("RATE", True, rating=5).status_code == 200
    assert action("RATE", True, rating=2).status_code == 409
    assert "position" not in client.get(path, headers=headers).json()["booking"]

    invoice = client.get(path, headers=headers).json()["booking"]["invoice"]
    assert invoice["status"] == "ISSUED" and invoice["total"] == 30000
    assert "fee" not in invoice and "events" not in invoice
    finance = api + "finance"
    assert client.get(finance).status_code == 403
    assert client.post(path + "/payment", json={"reference": "ABC123"}).status_code == 403

    def report():
        return client.post(path + "/payment", headers=headers, json={"reference": "ABC123"})

    assert report().status_code == 200
    assert report().status_code == 409
    driver = client.get(api + "inbox").json()[0]["booking"]["invoice"]
    assert driver["net"] == 27000 and driver["fee"] == 3000 and "reported" not in driver
    login(client, "admin")

    def ledger():
        return client.get(finance).json()[0]

    assert ledger()["status"] == "ISSUED"

    def settle(action, amount, version, reference="BANK123"):
        return client.post(
            finance + "/" + ref,
            json=dict(action=action, amount=amount, version=version, reference=reference),
        )

    assert settle("RELEASE_PAYOUT", 27000, 2).status_code == 409
    assert settle("REJECT_REPORT", 0, 2).status_code == 200
    assert report().status_code == 200
    assert settle("RECORD_PAYMENT", 29900, 4).status_code == 409
    assert settle("RECORD_PAYMENT", 30000, 4).status_code == 200
    assert settle("RECORD_PAYMENT", 30000, 4).status_code == 409
    if cancel:
        assert (
            client.post(
                path + "/case", headers=headers, json=dict(reason="Damaged item")
            ).status_code
            == 200
        )
        assert (
            client.post(path + "/case", headers=headers, json=dict(reason="Duplicate")).status_code
            == 409
        )
        assert settle("RELEASE_PAYOUT", 27000, 5, "BANK456").status_code == 409
        cases = api + "cases"
        case = client.get(cases).json()[0]["case"]

        def decide(amount):
            return client.post(
                cases + "/" + ref, json=dict(id=case["id"], note="Damage verified", amount=amount)
            )

        assert decide(30001).status_code == 409
        assert decide(cancel).status_code == 200
        assert decide(cancel).status_code == 409
        assert settle("RECORD_REFUND", cancel, 5).status_code == 409
        assert settle("RECORD_REFUND", cancel - 1, 5, "RETURN1").status_code == 409
        assert settle("RECORD_REFUND", cancel, 5, "RETURN1").status_code == 200
        assert settle("RECORD_REFUND", cancel, 6, "RETURN2").status_code == 409
        assert ledger()["net"] == (30000 - cancel) * 9 // 10
        assert "RETURN1" not in client.get(path, headers=headers).text
        assert settle("RELEASE_PAYOUT", ledger()["net"], 6, "BANK456").status_code == (
            200 if cancel < 30000 else 409
        )
        return
    assert settle("HOLD", 0, 5).status_code == 200
    assert settle("RELEASE_PAYOUT", 27000, 6, "BANK456").status_code == 409
    assert settle("RELEASE_HOLD", 0, 6).status_code == 200
    assert settle("RELEASE_PAYOUT", 27000, 7).status_code == 409
    assert settle("RELEASE_PAYOUT", 27000, 7, "BANK456").status_code == 200
    assert settle("RELEASE_PAYOUT", 27000, 7, "BANK456").status_code == 409
    assert ledger()["status"] == "SETTLED"
    receipt = client.get(path, headers=headers).json()["booking"]["invoice"]
    assert receipt["paidAt"] and "payoutReference" not in receipt


def test_commission_rounding():
    from app.services.market_finance import split

    assert split(10005, 0.1) == dict(rate=0.1, fee=1001, net=9004)


def test_company_market_denied(client, accounts):
    from .conftest import db_call

    db_call(lambda db: individual(db, accounts["carrier"]["id"], "Company"))
    login(client, "carrier")
    assert client.get("/api/v1/market/inbox").status_code == 403
    _, truck, _ = fixtures(accounts)
    truck.update(documents=[], payloadCapacityKg=3000, market=SETTINGS)
    truck.pop("driverId", None)
    denied = sync(client, trucks=[truck])
    assert "individual drivers" in denied.text
    truck.pop("market")
    result(sync(client, trucks=[truck]))
