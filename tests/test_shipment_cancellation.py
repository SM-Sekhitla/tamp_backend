import pytest
from app.services.records import needed, rows
from .conftest import db_call, login, result, rpc
from .test_workflow import fixtures, sync


def setup_match(client, accounts):
    from app.services.records import put
    load, truck, match = fixtures(accounts)
    login(client, "carrier")
    result(sync(client, trucks=[truck]))
    truck = db_call(lambda db: dict(needed(db, "trucks", truck["id"]).data))
    def seed(db):
        put(db, "loads", load, accounts["owner"]["id"])
        put(db, "matches", match)
    db_call(seed)
    login(client, "owner")
    return load, truck, match


def cancel(client, load, **extra):
    return rpc(client, 'commands.cancelTrip', {'loadId': load['id'], 'reason': 'Schedule changed', **extra}, True)


def confirmed(client, accounts):
    from app.services.records import put
    load, truck, match = setup_match(client, accounts)
    trip_id = "TP-cancellation-test"
    def seed(db):
        put(db, "loads", {**load, "status": "CONFIRMED"})
        put(db, "matches", {**match, "status": "CONFIRMED"})
        put(db, "trucks", {**truck, "status": "RESERVED"})
        put(db, "trips", {"id": trip_id, "matchId": match["id"], "loadId": load["id"], "truckId": truck["id"], "status": "SCHEDULED", "events": [], "progressPct": 0})
    db_call(seed)
    return load, truck, match, trip_id


def test_owner_can_cancel_after_last_allocation_cancelled(client, accounts):
    load, truck, match, trip_id = confirmed(client, accounts)
    result(cancel(client, load, truckId=truck['id']))
    result(cancel(client, load))
    result(cancel(client, load))
    def check(db):
        assert needed(db, 'loads', load['id']).data['status'] == 'CANCELLED'
        assert needed(db, 'trips', trip_id).data['status'] == 'CANCELLED'
        assert needed(db, 'trucks', truck['id']).data['status'] == 'AVAILABLE'
    db_call(check)


def test_owner_can_cancel_without_actionable_matches(client, accounts):
    load, truck, match = setup_match(client, accounts)
    db_call(lambda db: db.delete(needed(db, 'matches', match['id'])))
    result(cancel(client, load))
    assert db_call(lambda db: needed(db, 'loads', load['id']).data['status']) == 'CANCELLED'


def test_cancellation_withdraws_pending_suggestions(client, accounts):
    load, truck, match = setup_match(client, accounts)
    result(cancel(client, load))
    assert db_call(lambda db: needed(db, 'matches', match['id']).data['status']) == 'WITHDRAWN'


def test_owner_cancellation_still_cancels_active_trip(client, accounts):
    load, truck, match, trip_id = confirmed(client, accounts)
    result(cancel(client, load))
    def check(db):
        assert needed(db, 'trips', trip_id).data['status'] == 'CANCELLED'
        assert needed(db, 'matches', match['id']).data['status'] == 'WITHDRAWN'
        assert needed(db, 'trucks', truck['id']).data['status'] == 'AVAILABLE'
        assert all(row.data['status'] == 'CANCELLED' for row in rows(db, 'dispatches') if row.data['tripId'] == trip_id)
    db_call(check)


def test_completed_shipment_cannot_be_cancelled(client, accounts):
    load, truck, match, trip_id = confirmed(client, accounts)
    def complete(db):
        row = needed(db, 'loads', load['id'])
        row.data = {**row.data, 'status': 'COMPLETED'}
    db_call(complete)
    assert cancel(client, load).status_code == 409
    assert db_call(lambda db: needed(db, 'trips', trip_id).data['status']) == 'SCHEDULED'


@pytest.mark.parametrize("dispatch_status", ["OFFERED", "ACCEPTED"])
@pytest.mark.parametrize("actor", ["owner", "carrier"])
def test_allocation_cancel_closes_driver_offer(client, accounts, dispatch_status, actor):
    from app.services.records import put
    load, truck, match, trip_id = confirmed(client, accounts)
    def assignment(db):
        put(db, "dispatches", {"id": "DP-cancel-offer", "tripId": trip_id,
            "loadId": load["id"], "truckId": truck["id"], "status": dispatch_status,
            "driverId": accounts["driver"]["id"], "offeredAt": "2026-12-09T08:00:00Z",
            "timeline": []}, accounts["carrier"]["id"])
    db_call(assignment)
    login(client, actor)
    result(cancel(client, load, truckId=truck["id"]))
    assert db_call(lambda db: needed(db, "dispatches", "DP-cancel-offer").data["status"]) == "CANCELLED"
    login(client, "driver")
    assert rpc(client, "dispatch.action", {"tripId": trip_id, "action": "ACCEPT"}, True).status_code == 409
