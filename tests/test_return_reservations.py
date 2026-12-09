"""Integration regression cases. Use a dedicated TEST_DATABASE_URL only."""

from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy import select

from app.core.errors import AppError
from app.core.security import now
from app.db.models import MODELS, ReturnLoadReservation
from app.services.records import needed, put
from app.services.return_reservations import reconcile, require_slot, reserved_slots

from .conftest import db_call, login
from .test_workflow import fixtures


def seed(accounts):
    def create(db):
        load, truck, match = fixtures(accounts)
        db.info["active_organisation_id"] = None
        put(
            db,
            "vehicles",
            {"id": "VH-test", "verification": "VERIFIED", "registration": truck["registration"]},
            accounts["carrier"]["id"],
        )
        truck.update(
            vehicleId="VH-test",
            driverId=None,
            status="ON_TRIP",
            availableFrom=(now() - timedelta(days=1)).isoformat(),
            availableTo=(now() + timedelta(days=10)).isoformat(),
            vehicleVerification="VERIFIED",
        )
        load.update(
            id="LD-parent",
            reference="LD-parent",
            status="CONFIRMED",
            deliveryBy=(now() + timedelta(hours=12)).isoformat(),
        )
        next_load = {
            **deepcopy(load),
            "id": "LD-return",
            "reference": "LD-return",
            "status": "POSTED",
            "origin": load["destination"],
            "destination": load["origin"],
            "pickupWindow": {
                "from": (now() + timedelta(days=2)).isoformat(),
                "to": (now() + timedelta(days=2, hours=8)).isoformat(),
            },
            "deliveryBy": (now() + timedelta(days=3)).isoformat(),
            "targetRate": {"amount": 3500, "currency": "ZAR", "vat": "incl"},
        }
        put(db, "loads", load, accounts["owner"]["id"])
        put(db, "loads", next_load, accounts["owner"]["id"])
        put(db, "trucks", truck, accounts["carrier"]["id"])
        match.update(loadId=load["id"], status="CONFIRMED")
        put(db, "matches", match, accounts["owner"]["id"])
        put(
            db,
            "trips",
            {
                "id": "TP-parent",
                "matchId": match["id"],
                "status": "IN_TRANSIT",
                "events": [],
                "etaAt": None,
                "progressPct": 50,
            },
            accounts["owner"]["id"],
        )

    db_call(create)


def request_reservation(client, accounts):
    seed(accounts)
    login(client, "carrier")
    response = client.get("/api/v1/return-loads")
    assert response.status_code == 200, response.text
    candidate = next(c for c in response.json()["items"] if c["loadId"] == "LD-return")
    body = {
        "truckId": candidate["truckId"],
        "loadId": candidate["loadId"],
        "parentTripId": candidate["tripId"],
        "reviewHash": candidate["reviewHash"],
        "agreed": True,
    }
    response = client.post("/api/v1/return-loads/reservations", json=body)
    assert response.status_code == 200, response.text
    return response.json(), body


def approve(client, reservation):
    login(client, "owner")
    return client.post(
        f"/api/v1/return-loads/reservations/{reservation['id']}/respond",
        json={"action": "approve", "agreed": True, "termsHash": reservation["termsHash"]},
    )


def test_approval_preserves_current_trip_and_activates_once(client, accounts):
    reservation, body = request_reservation(client, accounts)
    assert (
        client.post("/api/v1/return-loads/reservations", json=body).json()["id"]
        == reservation["id"]
    )
    response = approve(client, reservation)
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "RESERVED"

    def before(db):
        assert needed(db, "trucks", "TR-test").data["status"] == "ON_TRIP"
        assert needed(db, "trips", "TP-parent").data["status"] == "IN_TRANSIT"
        assert len(list(db.scalars(select(MODELS["trips"])))) == 1
        assert reserved_slots(db, "LD-return") == 0  # Held by the confirmed match now
        with pytest.raises(AppError):
            require_slot(db, needed(db, "loads", "LD-return").data)
        parent = needed(db, "trips", "TP-parent")
        parent.data = {
            **parent.data,
            "status": "COMPLETED",
            "events": [{"status": "COMPLETED", "at": now().isoformat()}],
        }
        db.flush()
        reconcile(db, "TP-parent")
        reconcile(db, "TP-parent")
        row = db.get(ReturnLoadReservation, reservation["id"])
        assert row.status == "ACTIVATED"
        trip = needed(db, "trips", row.data["activatedTripId"]).data
        assert trip["status"] == "SCHEDULED" and trip["dispatchStatus"] == "NEEDS_DRIVER"
        assert trip["progressPct"] == 0 and trip["livePosition"] is None
        assert trip["parentTripId"] == "TP-parent"
        offer = needed(
            db, "match_offers", needed(db, "matches", trip["matchId"]).data["activeOfferId"]
        ).data
        from app.services.return_reservations import digest

        assert digest(offer["terms"]) == reservation["termsHash"] == offer["termsHash"]
        assert len(list(db.scalars(select(MODELS["trips"])))) == 2
        assert needed(db, "trucks", "TR-test").data["status"] == "RESERVED"
        assert reserved_slots(db, "LD-return") == 0
        assert len(list(db.scalars(select(MODELS["acceptances"])))) == 2

    db_call(before)


def test_stale_terms_and_wrong_tenant_are_rejected(client, accounts):
    reservation, _ = request_reservation(client, accounts)
    login(client, "other")
    assert client.get("/api/v1/return-loads/reservations").json() == []
    body = {"action": "approve", "agreed": True, "termsHash": reservation["termsHash"]}
    path = f"/api/v1/return-loads/reservations/{reservation['id']}/respond"
    assert client.post(path, json=body).status_code == 403
    login(client, "carrier")
    assert client.post(path, json=body).status_code == 403
    login(client, "owner")
    assert client.post(path, json={**body, "termsHash": "0" * 64}).status_code == 409
    assert client.post(path, json={**body, "agreed": False}).status_code == 400

    def change(db):
        row = needed(db, "loads", "LD-return")
        row.data = {**row.data, "targetRate": {"amount": 999, "currency": "ZAR", "vat": "incl"}}

    db_call(change)
    assert client.post(path, json=body).status_code == 409


def test_delay_requires_review_and_releases_future_slot(client, accounts):
    reservation, _ = request_reservation(client, accounts)
    assert approve(client, reservation).status_code == 200

    def delay(db):
        parent = needed(db, "trips", "TP-parent")
        parent.data = {**parent.data, "etaAt": (now() + timedelta(days=4)).isoformat()}
        db.flush()
        reconcile(db, "TP-parent")
        assert db.get(ReturnLoadReservation, reservation["id"]).status == "NEEDS_REVIEW"
        assert reserved_slots(db, "LD-return") == 0
        assert len(list(db.scalars(select(MODELS["trips"])))) == 1

    db_call(delay)


def test_cancellation_requires_reason_and_is_idempotent(client, accounts):
    reservation, _ = request_reservation(client, accounts)
    assert approve(client, reservation).status_code == 200
    body = {"action": "cancel", "termsHash": reservation["termsHash"]}
    path = f"/api/v1/return-loads/reservations/{reservation['id']}/respond"
    assert client.post(path, json=body).status_code == 400
    for _ in range(2):
        response = client.post(path, json={**body, "reason": "Plans changed"})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "CANCELLED"
    assert db_call(lambda db: reserved_slots(db, "LD-return")) == 0


def test_parent_cancellation_blocks_next_trip(client, accounts):
    reservation, _ = request_reservation(client, accounts)
    assert approve(client, reservation).status_code == 200

    def cancel(db):
        row = needed(db, "trips", "TP-parent")
        row.data = {**row.data, "status": "CANCELLED"}
        db.flush()
        reconcile(db, "TP-parent")
        assert db.get(ReturnLoadReservation, reservation["id"]).status == "NEEDS_REVIEW"

    db_call(cancel)


def test_only_one_future_slot_can_be_approved(client, accounts):
    first, _ = request_reservation(client, accounts)

    def clone_truck(db):
        truck = deepcopy(needed(db, "trucks", "TR-test").data)
        truck.update(id="TR-second", registration="SECOND GP", vehicleId="VH-second")
        put(
            db,
            "vehicles",
            {"id": "VH-second", "verification": "VERIFIED", "registration": "SECOND GP"},
            accounts["carrier"]["id"],
        )
        put(db, "trucks", truck, accounts["carrier"]["id"])
        source = deepcopy(needed(db, "loads", "LD-parent").data)
        source.update(id="LD-parent-second", reference="LD-parent-second")
        put(db, "loads", source, accounts["owner"]["id"])
        match = deepcopy(needed(db, "matches", "MT-test").data)
        match.update(id="MT-second", loadId=source["id"], truckPostingId=truck["id"])
        put(db, "matches", match, accounts["owner"]["id"])
        put(
            db,
            "trips",
            {
                "id": "TP-second",
                "matchId": match["id"],
                "status": "IN_TRANSIT",
                "events": [],
                "etaAt": None,
                "progressPct": 50,
            },
            accounts["owner"]["id"],
        )

    db_call(clone_truck)
    candidate = next(
        c for c in client.get("/api/v1/return-loads").json()["items"] if c["truckId"] == "TR-second"
    )
    response = client.post(
        "/api/v1/return-loads/reservations",
        json={
            "truckId": candidate["truckId"],
            "loadId": candidate["loadId"],
            "parentTripId": candidate["tripId"],
            "reviewHash": candidate["reviewHash"],
            "agreed": True,
        },
    )
    assert response.status_code == 200, response.text
    second = response.json()
    assert approve(client, first).status_code == 200
    assert approve(client, second).status_code == 409
    assert db_call(lambda db: reserved_slots(db, "LD-return")) == 0


def test_failed_activation_rolls_back_all_new_operational_records(client, accounts, monkeypatch):
    first, _ = request_reservation(client, accounts)
    assert approve(client, first).status_code == 200

    def fail(*args, **kwargs):
        raise AppError("Dispatch eligibility changed", 409)

    monkeypatch.setattr("app.controllers.commands.create_confirmed_trip", fail)

    def complete(db):
        parent = needed(db, "trips", "TP-parent")
        parent.data = {
            **parent.data,
            "status": "COMPLETED",
            "events": [{"status": "COMPLETED", "at": now().isoformat()}],
        }
        db.flush()
        reconcile(db, "TP-parent")
        assert db.get(ReturnLoadReservation, first["id"]).status == "NEEDS_REVIEW"
        assert len(list(db.scalars(select(MODELS["matches"])))) == 2
        assert len(list(db.scalars(select(MODELS["trips"])))) == 1
        assert len(list(db.scalars(select(MODELS["acceptances"])))) == 2
        assert needed(db, "loads", "LD-return").data["status"] == "CONFIRMED"

    db_call(complete)


def test_return_reservations_require_team_access(client, accounts):
    assert client.get("/api/v1/return-loads/reservations").status_code == 401
    login(client, "driver")
    assert client.get("/api/v1/return-loads/reservations").status_code == 403


def test_return_alert_delivery_is_private_and_idempotent(client, accounts):
    from app.services.return_reservations import announce

    reservation, _ = request_reservation(client, accounts)

    def verify(db):
        row = db.get(ReturnLoadReservation, reservation["id"])
        before = list(db.scalars(select(MODELS["notifications"])))
        inbox = [n for n in before if n.data.get("subjectType") == "RETURN_RESERVATION"]
        assert inbox
        assert {n.organisation_id for n in inbox} == {row.supplier_id, row.organisation_id}
        assert all(n.data["unread"] for n in inbox)
        inbox[0].data = {**inbox[0].data, "unread": False}
        db.flush()
        announce(db, row, "Duplicate retry", "Must not create another alert")
        assert len(list(db.scalars(select(MODELS["notifications"])))) == len(before)
        receipts = row.data["notificationDeliveries"]
        assert all(
            r["channel"] == "IN_APP" and r["recipientCount"] > 0
            for event in receipts.values()
            for r in event.values()
        )

    db_call(verify)


def test_pickup_risk_alert_does_not_repeat_on_worker_ticks(client, accounts):
    reservation, _ = request_reservation(client, accounts)
    assert approve(client, reservation).status_code == 200

    def verify(db):
        row = db.get(ReturnLoadReservation, reservation["id"])
        parent = needed(db, "trips", "TP-parent")
        put(db, "trips", {**parent.data, "operationalStatus": "DELAYED"})
        reconcile(db)
        assert row.status == "RESERVED"
        assert "PICKUP_RISK" in row.data["notificationDeliveries"]
        notifications = MODELS["notifications"]
        first = len(list(db.scalars(select(notifications))))
        reconcile(db)
        assert len(list(db.scalars(select(notifications)))) == first

    db_call(verify)


def test_return_pickup_warning_reports_shortfall(client, accounts):
    from app.services.matching import dt
    from app.services.return_reservations import warn_delay

    reservation, _ = request_reservation(client, accounts)

    def verify(db):
        row = db.get(ReturnLoadReservation, reservation["id"])
        parent = needed(db, "trips", "TP-parent").data
        closes = dt(row.data["planning"]["pickupWindow"]["to"])
        preparation = (
            row.data["preferences"]["turnaroundMinutes"] + row.data["planning"]["travelMinutes"]
        )
        parent = {
            **parent,
            "etaAt": (closes - timedelta(minutes=preparation) + timedelta(minutes=15)).isoformat(),
        }
        warn_delay(db, row, parent)
        alerts = [
            n
            for n in db.scalars(select(MODELS["notifications"]))
            if n.data["title"] == "Return pickup at risk"
        ]
        assert alerts and all("15 minutes after" in n.data["detail"] for n in alerts)

    db_call(verify)


def test_approval_creates_waybill_before_parent_completion_and_driver_sees_it(client, accounts):
    reservation, _ = request_reservation(client, accounts)
    approved = approve(client, reservation).json()
    assert approved["confirmedMatchId"]
    def verify(db):
        match = needed(db, "matches", approved["confirmedMatchId"]).data
        assert match["status"] == "CONFIRMED"
        assert needed(db, "loads", "LD-return").data["status"] == "CONFIRMED"
        assert len(list(db.scalars(select(MODELS["trips"])))) == 1
        put(db, "dispatches", {"id": "DP-parent", "tripId": "TP-parent", "loadId": "LD-parent",
            "truckId": "TR-test", "driverId": accounts["driver"]["id"], "status": "ACCEPTED"}, accounts["carrier"]["id"])
    db_call(verify)
    login(client, "driver")
    response = client.get("/api/v1/return-loads/upcoming-driver-jobs")
    assert response.status_code == 200, response.text
    jobs = response.json()
    assert [job["id"] for job in jobs] == [reservation["id"]]
    assert "rate" not in jobs[0] and "commercialTerms" not in jobs[0]
    def unassign(db):
        dispatch = needed(db, "dispatches", "DP-parent").data
        put(db, "dispatches", {**dispatch, "status": "CANCELLED"})
    db_call(unassign)
    assert client.get("/api/v1/return-loads/upcoming-driver-jobs").json() == []
    login(client, "owner")
    assert client.get("/api/v1/return-loads/upcoming-driver-jobs").status_code == 403


def test_cancelling_confirmed_upcoming_waybill_reopens_load(client, accounts):
    reservation, _ = request_reservation(client, accounts)
    approved = approve(client, reservation).json()
    response = client.post(f"/api/v1/return-loads/reservations/{reservation['id']}/respond", json={
        "action": "cancel", "termsHash": reservation["termsHash"], "reason": "Customer plans changed"})
    assert response.status_code == 200, response.text
    def verify(db):
        assert needed(db, "matches", approved["confirmedMatchId"]).data["status"] == "CANCELLED"
        assert needed(db, "loads", "LD-return").data["status"] == "POSTED"
        assert len(list(db.scalars(select(MODELS["trips"])))) == 1
    db_call(verify)


def test_timing_review_recovers_using_actual_completion_into_same_late_waybill(client, accounts, monkeypatch):
    from app.services.matching import dt
    reservation, _ = request_reservation(client, accounts)
    approved = approve(client, reservation).json()
    closes = dt(reservation["planning"]["pickupWindow"]["to"])
    monkeypatch.setattr("app.services.return_reservations.now", lambda: closes + timedelta(minutes=8))
    def verify(db):
        parent = needed(db, "trips", "TP-parent")
        parent.data = {**parent.data, "status": "COMPLETED", "events": [
            {"status": "COMPLETED", "at": (closes - timedelta(minutes=15)).isoformat()},
            {"status": "NOTE", "at": (closes + timedelta(minutes=5)).isoformat()}]}
        reservation_row = db.get(ReturnLoadReservation, reservation["id"])
        reservation_row.status = "NEEDS_REVIEW"
        reservation_row.data = {**reservation_row.data, "history": [*reservation_row.data["history"],
            {"event": "RETURN_LOAD_NEEDS_REVIEW", "detail": "The current delivery estimate needs updating"}]}
        db.flush()
        reconcile(db, "TP-parent")
        reconcile(db, "TP-parent")
        assert reservation_row.status == "ACTIVATED"
        assert reservation_row.data["activatedMatchId"] == approved["confirmedMatchId"]
        assert dt(reservation_row.data["handover"]["completedAt"]) == closes - timedelta(minutes=15)
        trip = needed(db, "trips", reservation_row.data["activatedTripId"]).data
        assert trip["operationalStatus"] == "ACTION_REQUIRED"
        assert "Pickup window has passed" in trip["returnPickupWarning"]
        assert len(list(db.scalars(select(MODELS["trips"])))) == 2
        assert len(list(db.scalars(select(MODELS["matches"])))) == 2
        assert "PICKUP_WINDOW_PASSED" in reservation_row.data["notificationDeliveries"]
    db_call(verify)


def test_new_return_match_notifications_are_private_and_not_repeated(client, accounts):
    from app.services.notifications import create_return_match_notifications
    seed(accounts)
    def verify(db):
        previous_org = db.info.get("active_organisation_id")
        assert create_return_match_notifications(db) > 0
        alerts = [n for n in db.scalars(select(MODELS["notifications"]))
                  if n.data.get("subjectType") == "RETURN_MATCH"]
        assert alerts
        assert all(n.owner_id == accounts["carrier"]["id"] for n in alerts)
        assert all(n.data["subjectId"] == "LD-return" for n in alerts)
        assert all(n.data["unread"] for n in alerts)
        alerts[0].data = {**alerts[0].data, "unread": False}
        db.flush()
        assert create_return_match_notifications(db) == 0
        assert db.info.get("active_organisation_id") == previous_org
        again = [n for n in db.scalars(select(MODELS["notifications"]))
                 if n.data.get("subjectType") == "RETURN_MATCH"]
        assert len(again) == len(alerts)
        # A changing projection must not produce another alert for this match.
        parent = needed(db, "trips", "TP-parent")
        put(db, "trips", {**parent.data, "etaAt": (now() + timedelta(hours=13)).isoformat()})
        assert create_return_match_notifications(db) == 0
    db_call(verify)
