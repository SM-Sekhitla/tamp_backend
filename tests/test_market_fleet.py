import pytest
from pydantic import ValidationError

from app.schemas.domain import Truck
from app.services.matching import score

from .conftest import login, result, rpc
from .test_workflow import fixtures, sync

SETTINGS = dict(mode="MARKET", serviceRadiusKm=30, minimumCharge=250, ratePerKm=12,
                helpers=1, loadingAssistance=True, covered=True, immediate=True,
                scheduled=True, selfDrive=True, category="HEAVY_TRUCK")


def test_market_channels(accounts):
    load, truck, _ = fixtures(accounts)
    parties = (accounts["carrier"], accounts["owner"])
    for mode in ("MARKET", "BOTH", "OFF"):
        truck["market"] = dict(SETTINGS, mode=mode)
        Truck.model_validate(truck)
        assert score(load, truck, *parties)["passed"] == (mode != "MARKET")
    for bad in [dict(serviceRadiusKm=0), dict(ratePerKm=-1), dict(immediate=False, scheduled=False),
                dict(minimumCharge=0, ratePerKm=0), dict(loadingAssistance=False)]:
        with pytest.raises(ValidationError):
            Truck.model_validate({**truck, "market": {**SETTINGS, **bad}})


def test_local_vehicle_roundtrip(client, accounts):
    login(client, "carrier")
    _, truck, _ = fixtures(accounts)
    truck.update(documents=[], payloadCapacityKg=850)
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
    truck.update(vehicleId="VH-market", bodyType="BAKKIE", payloadCapacityKg=850,
                 market=dict(SETTINGS, category="BAKKIE"), availableFrom="2025-01-01T00:00:00Z")
    owner = truck["transporterId"]

    def seed(db):
        put(db, "vehicles", dict(id="VH-market", ownerId=owner, verification="VERIFIED", status="ACTIVE"), owner)
        put(db, "trucks", truck, owner)

    db_call(seed)
    query = dict(origin={k: PLACE[k] for k in ("lat", "lng")},
                 destination={k: DEST[k] for k in ("lat", "lng")}, category="ANY")

    def search(**changes):
        r = client.post("/api/v1/market/search", json={**query, **changes})
        assert r.status_code == 200, r.text
        return r.json()["vehicles"]

    assert not search(weightKg=851)
    assert not search(category="MINI_TRUCK")
    assert not search(origin=query["destination"], destination=query["origin"])
    matches = search(weightKg=850, assistance=True)
    assert len(matches) == 1
    assert set(matches[0]) == {"provider", "category", "pickupBandKm", "payloadKg",
                               "volumeM3", "covered", "assistance", "helpers", "score", "breakdown", "rating", "estimateZar"}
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
        vehicles = [dict(provider="Local", pickupBandKm=5, estimateZar=600, rating=5, slack=60),
                    dict(provider="Budget", pickupBandKm=30, estimateZar=300, rating=None, slack=10)]
        return rank(vehicles, rules, SimpleNamespace(weightKg=None, volumeM3=None))

    assert compare(DEFAULT)[0]["provider"] == "Local"
    price = Weights(proximity=0, suitability=0, timing=0, price=100, rating=0)
    ranked = compare(DEFAULT.model_copy(update=dict(weights=price, minimumScore=75)))
    assert len(ranked) == 1 and ranked[0]["provider"] == "Budget"
