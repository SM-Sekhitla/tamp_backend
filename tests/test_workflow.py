from datetime import timedelta
from types import SimpleNamespace

from app.core.security import now
from app.services.maps import _route_token

from .conftest import db_call, login, result, rpc

PLACE = {"label": "Johannesburg", "province": "GP", "lat": -26.2041, "lng": 28.0473}
DEST = {"label": "Pretoria", "province": "GP", "lat": -25.7479, "lng": 28.2293}


def fixtures(accounts):
    start = (now() + timedelta(days=1)).isoformat()
    end = (now() + timedelta(days=2)).isoformat()
    load = dict(
        id="LD-test",
        reference="LD-test",
        ownerId=accounts["owner"]["id"],
        cargoType="GENERAL_PALLETISED",
        weightKg=10000,
        origin=PLACE,
        destination=DEST,
        distanceKm=70,
        pickupWindow={"from": start, "to": end},
        deliveryBy=end,
        status="POSTED",
        createdAt=now().isoformat(),
        requiredBodyTypes=["TAUTLINER"],
    )
    truck = dict(
        id="TR-test",
        transporterId=accounts["carrier"]["id"],
        driverId=accounts["driver"]["id"],
        registration="ABC123GP",
        licenceNumber="LIC-ABC123GP",
        licenceExpiry=(now() + timedelta(days=365)).date().isoformat(),
        documents=["/api/uploads/licence", "/api/uploads/roadworthy", "/api/uploads/insurance"],
        bodyType="TAUTLINER",
        payloadCapacityKg=12000,
        currentLocation=PLACE,
        availableFrom=start,
        availableTo=end,
        status="AVAILABLE",
        createdAt=now().isoformat(),
    )
    match = dict(
        id="MT-test",
        loadId=load["id"],
        truckPostingId=truck["id"],
        score=99,
        breakdown=[],
        hardFilterResults=[],
        status="SUGGESTED",
        initiatedBy="SYSTEM",
        expiresAt=end,
        createdAt=now().isoformat(),
    )
    return load, truck, match


def sync(client, **changes):
    return rpc(client, "snapshot.sync", {"upserts": changes, "deleteIds": {}}, True)


def setup_match(client, accounts):
    load, truck, match = fixtures(accounts)
    login(client, "carrier")
    result(sync(client, trucks=[truck]))
    login(client, "owner")
    result(sync(client, loads=[load], matches=[match]))
    return load, truck, match


def prepare_offer(client, load, truck):
    route = {
        "distanceKm": 70,
        "durationMin": 60,
        "geometry": {
            "type": "LineString",
            "coordinates": [
                [load["origin"]["lng"], load["origin"]["lat"]],
                [load["destination"]["lng"], load["destination"]["lat"]],
            ],
        },
        "provider": "test",
    }
    journey, _ = _route_token(
        route,
        SimpleNamespace(**load["origin"]),
        SimpleNamespace(**load["destination"]),
    )
    deadhead, _ = _route_token(
        {**route, "distanceKm": 0, "durationMin": 0},
        SimpleNamespace(**truck["currentLocation"]),
        SimpleNamespace(**load["origin"]),
    )
    prepared = result(
        rpc(
            client,
            "commands.prepareOffer",
            {
                "loadId": load["id"],
                "truckId": truck["id"],
                "journeyRouteToken": journey,
                "deadheadRouteToken": deadhead,
            },
            True,
        )
    )
    return {
        "offerId": prepared["id"],
        "revision": prepared["revision"],
        "termsHash": prepared["termsHash"],
    }


def test_complete_freight_lifecycle(client, accounts):
    load, truck, match = setup_match(client, accounts)
    saved_load = result(rpc(client, "snapshot.load"))["loads"][0]
    assert saved_load["trucksRequired"] == 1
    assert saved_load["pricingMode"] == "PLATFORM"
    assert saved_load["platformQuote"] == saved_load["targetRate"]
    proof = prepare_offer(client, load, truck)
    result(
        rpc(client, "commands.acceptMatch", {"loadId": load["id"], "truckId": truck["id"], **proof}, True)
    )
    assert rpc(client, "commands.confirmMatch", {"loadId": load["id"]}, True).status_code == 403
    login(client, "carrier")
    trip_id = result(rpc(client, "commands.confirmMatch", {"loadId": load["id"], **proof}, True))["tripId"]
    assert rpc(client, "commands.confirmMatch", {"loadId": load["id"]}, True).status_code == 409
    login(client, "driver")
    result(rpc(client, "dispatch.action", {"tripId": trip_id, "action": "ACCEPT"}, True))
    assert (
        result(rpc(client, "commands.advanceTrip", {"loadId": load["id"]}, True))["status"]
        == "EN_ROUTE_PICKUP"
    )

    def enter_zone(db, zone):
        from app.db.models import VehiclePosition
        from app.services.records import needed

        row = needed(db, "trips", trip_id)
        row.data = {
            **row.data,
            "geofences": {
                **row.data.get("geofences", {}),
                zone: {"inside": True, "distanceM": 10, "enteredAt": now().isoformat()},
            },
        }
        point = PLACE if zone == "PICKUP" else DEST
        db.add(
            VehiclePosition(
                trip_id=trip_id,
                truck_id=truck["id"],
                reported_by=accounts["driver"]["id"],
                recorded_at=now(),
                received_at=now(),
                lat=point["lat"],
                lng=point["lng"],
                accuracy_m=10,
            )
        )

    db_call(lambda db: enter_zone(db, "PICKUP"))
    assert result(rpc(client, "commands.advanceTrip", {"loadId": load["id"]}, True))["status"] == "AT_PICKUP"
    assert (
        result(
            rpc(
                client,
                "commands.advanceTrip",
                {"loadId": load["id"], "proof": {"recipientName": "Pickup Contact"}},
                True,
            )
        )["status"]
        == "LOADED"
    )
    assert result(rpc(client, "commands.advanceTrip", {"loadId": load["id"]}, True))["status"] == "IN_TRANSIT"
    db_call(lambda db: enter_zone(db, "DESTINATION"))
    assert (
        result(rpc(client, "commands.advanceTrip", {"loadId": load["id"]}, True))["status"]
        == "AT_DROPOFF"
    )
    assert rpc(client, "commands.advanceTrip", {"loadId": load["id"]}, True).status_code == 400
    delivery = result(
        rpc(
            client,
            "commands.advanceTrip",
            {"loadId": load["id"], "proof": {"recipientName": "Recipient"}},
            True,
        )
    )
    assert delivery["status"] == "COMPLETED"
    assert delivery["progressPct"] == 100
    login(client, "owner")
    snap = result(rpc(client, "snapshot.load"))
    assert snap["loads"][0]["status"] == "COMPLETED"
    assert snap["trips"][0]["id"] == trip_id
    assert [event["status"] for event in snap["trips"][0]["events"][-2:]] == [
        "DELIVERED",
        "COMPLETED",
    ]
    assert len(snap["acceptances"]) == 2
    assert len(snap["invoices"]) == 1
    invoice = snap["invoices"][0]
    assert invoice["status"] == "ISSUED"
    assert invoice["total"] > 0
    assert invoice["carrierPayout"] < invoice["total"]
    login(client, "admin")
    result(
        rpc(
            client,
            "finance.invoiceAction",
            {"invoiceId": invoice["id"], "action": "RECORD_PAYMENT", "reference": "TEST-PAY-1"},
            True,
        )
    )
    result(
        rpc(
            client,
            "finance.invoiceAction",
            {"invoiceId": invoice["id"], "action": "RELEASE_PAYOUT", "reference": "TEST-OUT-1"},
            True,
        )
    )
    settled = result(rpc(client, "snapshot.load"))["invoices"][0]
    assert settled["status"] == "SETTLED"
    assert len(result(rpc(client, "snapshot.load"))["transactions"]) == 2
    login(client, "owner")
    result(
        sync(
            client,
            ratings=[
                dict(
                    id="RT-test",
                    tripId=trip_id,
                    raterId=accounts["owner"]["id"],
                    rateeId=accounts["carrier"]["id"],
                    stars=5,
                    tags=[],
                    createdAt=now().isoformat(),
                )
            ],
        )
    )
    login(client, "carrier")
    assert result(rpc(client, "notifications.unreadCount")) > 0
    result(rpc(client, "notifications.markRead", {}, True))
    assert result(rpc(client, "notifications.unreadCount")) == 0


def test_driver_dispatch_requires_acceptance(client, accounts):
    load, truck, _match = setup_match(client, accounts)
    proof = prepare_offer(client, load, truck)
    result(rpc(client, "commands.acceptMatch", {"loadId": load["id"], "truckId": truck["id"], **proof}, True))
    login(client, "carrier")
    trip_id = result(rpc(client, "commands.confirmMatch", {"loadId": load["id"], **proof}, True))["tripId"]
    dispatches = result(rpc(client, "snapshot.load"))["dispatches"]
    assert len(dispatches) == 1
    assert dispatches[0]["driverId"] == accounts["driver"]["id"]
    assert dispatches[0]["status"] == "OFFERED"
    login(client, "driver")
    assert rpc(client, "commands.advanceTrip", {"loadId": load["id"]}, True).status_code == 409
    accepted = result(rpc(client, "dispatch.action", {"tripId": trip_id, "action": "ACCEPT"}, True))
    assert accepted["dispatch"]["status"] == "ACCEPTED"
    conversation = result(rpc(client, "messages.conversations"))[0]
    sent = result(
        rpc(
            client,
            "messages.send",
            {"conversationId": conversation["id"], "text": "Driver ready for collection"},
            True,
        )
    )
    assert sent["text"] == "Driver ready for collection"
    assert result(rpc(client, "commands.advanceTrip", {"loadId": load["id"]}, True))["status"] == "EN_ROUTE_PICKUP"
    login(client, "owner")
    owner_conversation = result(rpc(client, "messages.conversations"))[0]
    assert owner_conversation["unreadCount"] > 0
    assert any(
        message["text"] == "Driver ready for collection"
        for message in result(
            rpc(client, "messages.list", {"conversationId": owner_conversation["id"]})
        )
    )


def test_ownership_server_fields_and_atomicity(client, accounts):
    load, truck, match = setup_match(client, accounts)
    login(client, "other")
    assert sync(client, loads=[{**load, "weightKg": 999}]).status_code == 403
    assert (
        sync(client, trucks=[{**truck, "transporterId": accounts["other"]["id"]}]).status_code
        == 403
    )
    assert (
        rpc(
            client, "commands.acceptMatch", {"loadId": load["id"], "truckId": truck["id"]}, True
        ).status_code
        == 403
    )
    assert not result(rpc(client, "snapshot.load"))["loads"]
    login(client, "owner")
    assert sync(client, matches=[{**match, "status": "CONFIRMED"}]).status_code == 409
    fresh = {**load, "id": "LD-rollback", "reference": "LD-rollback"}
    assert (
        sync(
            client,
            loads=[fresh],
            matches=[{**match, "id": "MT-forged", "loadId": "LD-rollback", "status": "CONFIRMED"}],
        ).status_code
        == 403
    )
    assert not any(
        item["id"] == "LD-rollback" for item in result(rpc(client, "snapshot.load"))["loads"]
    )
    carrier = next(
        p
        for p in result(rpc(client, "snapshot.load"))["parties"]
        if p["id"] == accounts["carrier"]["id"]
    )
    assert carrier["email"] == "" and carrier["phone"] == ""


def test_offer_revision_and_hash_are_enforced(client, accounts):
    load, truck, match = setup_match(client, accounts)
    proof = prepare_offer(client, load, truck)
    repeated = prepare_offer(client, load, truck)
    assert repeated == proof
    assert (
        rpc(
            client,
            "commands.acceptMatch",
            {
                "loadId": load["id"],
                "truckId": truck["id"],
                **proof,
                "termsHash": "0" * 64,
            },
            True,
        ).status_code
        == 409
    )
    result(
        rpc(
            client,
            "commands.acceptMatch",
            {"loadId": load["id"], "truckId": truck["id"], **proof},
            True,
        )
    )

    # Live GPS can move after the Freight Owner accepts. Transporter review
    # must still use the exact accepted revision instead of creating an OPEN
    # replacement whose ownerAcceptedAt is empty.
    def move_truck(db):
        from app.services.records import needed, put, rows

        row = needed(db, "trucks", truck["id"], True)
        put(
            db,
            "trucks",
            {
                **row.data,
                "currentLocation": {
                    **row.data["currentLocation"],
                    "label": "Johannesburg live position",
                    "lat": row.data["currentLocation"]["lat"] + 0.0001,
                },
            },
        )
        for offer_row in rows(db, "match_offers"):
            if offer_row.data["matchId"] == match["id"]:
                put(
                    db,
                    "match_offers",
                    {
                        **offer_row.data,
                        "expiresAt": (now() - timedelta(minutes=1)).isoformat(),
                    },
                )

    db_call(move_truck)
    login(client, "carrier")
    carrier_view = prepare_offer(client, load, truck)
    assert carrier_view == proof
    confirmed = result(
        rpc(
            client,
            "commands.confirmMatch",
            {"loadId": load["id"], "truckId": truck["id"], **carrier_view},
            True,
        )
    )
    assert confirmed["tripId"]


def test_tracking_is_signed_and_private(client, accounts):
    load, _, _ = fixtures(accounts)
    login(client, "owner")
    result(sync(client, loads=[load]))
    token = result(rpc(client, "tracking.link", {"loadId": "LD-test"}))["token"]
    result(rpc(client, "auth.logout", {}, True))
    view = result(rpc(client, "tracking.view", {"token": token}))
    assert "targetRate" not in view["loads"][0]
    assert view["parties"] == []
    assert view["vehicle"] is None
    assert rpc(client, "tracking.view", {"token": "LD-test"}).status_code == 404
    assert rpc(client, "tracking.view", {"token": token + "bad"}).status_code == 404


def test_generated_suggestions_and_snapshot_roundtrip(client, accounts):
    load, truck, _ = fixtures(accounts)
    login(client, "carrier")
    result(sync(client, trucks=[truck]))
    login(client, "owner")
    saved = result(sync(client, loads=[load]))["snapshot"]
    assert len(saved["matches"]) == 1
    assert saved["matches"][0]["breakdown"]
    assert saved["loads"][0]["targetRate"]["amount"] > 0
    # An unrelated carrier may see an open load but cannot rewrite its rate.
    login(client, "carrier")
    exposed = result(rpc(client, "snapshot.load"))
    assert (
        sync(
            client,
            loads=[
                {
                    **exposed["loads"][0],
                    "targetRate": {"amount": 1, "currency": "ZAR", "vat": "incl"},
                }
            ],
        ).status_code
        == 403
    )
    # Re-saving normalized inventory is idempotent.
    result(sync(client, trucks=exposed["trucks"]))


def test_concurrent_acceptance_has_one_winner(client, accounts):
    from concurrent.futures import ThreadPoolExecutor

    from fastapi.testclient import TestClient

    from app.main import app

    load, truck, _ = setup_match(client, accounts)
    login(client, "carrier")
    result(sync(client, trucks=[{**truck, "id": "TR-second", "registration": "SECOND"}]))
    login(client, "owner")
    cookie = client.cookies["tamp_session"]
    first_proof = prepare_offer(client, load, truck)
    snapshot = result(rpc(client, "snapshot.load"))
    second_match = next(m for m in snapshot["matches"] if m["truckPostingId"] == "TR-second")
    second_truck = next(t for t in snapshot["trucks"] if t["id"] == "TR-second")
    assert second_match
    second_proof = prepare_offer(client, load, second_truck)

    def accept(pair):
        truck_id, proof = pair
        with TestClient(app, headers={"X-TAMP-Request": "1", "Host": "localhost"}) as c:
            c.cookies.set("tamp_session", cookie)
            return rpc(
                c,
                "commands.acceptMatch",
                {"loadId": load["id"], "truckId": truck_id, **proof},
                True,
            ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(
            pool.map(accept, [(truck["id"], first_proof), ("TR-second", second_proof)])
        )
    assert statuses.count(200) == 1
    assert all(code in [200, 404, 409] for code in statuses)
    snap = result(rpc(client, "snapshot.load"))
    assert sum(m["status"] == "ACCEPTED" for m in snap["matches"]) == 1


def test_public_tracking_identifies_only_confirmed_vehicle(client, accounts):
    load, truck, match = fixtures(accounts)
    truck.update(make="Volvo", model="FH12")
    from app.services.records import put

    login(client, "carrier")
    result(sync(client, trucks=[truck]))

    def seed(db):
        put(db, "loads", load, load["ownerId"])
        put(db, "matches", {**match, "status": "CONFIRMED"}, load["ownerId"])
        put(
            db,
            "trips",
            dict(
                id="TP-test",
                matchId=match["id"],
                loadId=load["id"],
                truckId=truck["id"],
                driverId=truck["driverId"],
                status="LOADED",
                progressPct=45,
                events=[],
            ),
            truck["transporterId"],
        )

    db_call(seed)
    login(client, "owner")
    token = result(rpc(client, "tracking.link", {"loadId": load["id"]}))["token"]
    result(rpc(client, "auth.logout", {}, True))
    view = result(rpc(client, "tracking.view", {"token": token}))
    assert view["vehicle"] == dict(
        companyName="carrier Co",
        registration="ABC123GP",
        make="Volvo",
        model="FH12",
        bodyType="TAUTLINER",
    )
    assert not view["parties"] and not view["trucks"]
    assert "driverId" not in view["trips"][0]
    assert "ownerId" not in view["loads"][0]
    assert accounts["driver"]["id"] not in str(view)


def test_owner_cannot_cancel_after_delivery(client, accounts):
    from app.services.records import put

    load, truck, match = fixtures(accounts)
    login(client, "carrier")
    result(sync(client, trucks=[truck]))

    def seed(db):
        put(db, "loads", {**load, "status": "CONFIRMED"}, load["ownerId"])
        put(db, "matches", {**match, "status": "CONFIRMED"}, load["ownerId"])
        put(
            db,
            "trips",
            dict(
                id="TP-finished",
                matchId=match["id"],
                status="DELIVERED",
                progressPct=100,
                events=[],
            ),
            truck["transporterId"],
        )

    db_call(seed)
    login(client, "owner")
    for target in ({}, {"truckId": truck["id"]}):
        response = rpc(
            client,
            "commands.cancelTrip",
            {"loadId": load["id"], "reason": "Schedule changed", **target},
            True,
        )
        assert response.status_code == 409, response.text
    snapshot = result(rpc(client, "snapshot.load"))
    assert snapshot["loads"][0]["status"] == "CONFIRMED"
    assert snapshot["trips"][0]["status"] == "DELIVERED"
