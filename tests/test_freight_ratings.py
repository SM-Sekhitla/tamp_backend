from app.core.security import iso
from app.services.records import needed, put, rows
from .conftest import db_call, result
from .test_shipment_cancellation import confirmed
from .test_workflow import sync


def test_rating_is_once_only_and_does_not_close_shipment(client, accounts):
    load, truck, match, trip_id = confirmed(client, accounts)
    def completed(db):
        trip = needed(db, "trips", trip_id).data
        put(db, "trips", {**trip, "status": "DELIVERED", "assignedDriverId": accounts["driver"]["id"]})
    db_call(completed)
    rating = {"id": "RT-once", "tripId": trip_id, "raterId": accounts["owner"]["id"], "rateeId": accounts["carrier"]["id"], "stars": 5, "tags": ["On time"],
              "comment": "Excellent delivery", "createdAt": iso()}
    result(sync(client, ratings=[rating]))
    def verify(db):
        saved = rows(db, "ratings")
        assert len(saved) == 1
        assert saved[0].data["stars"] == 5
        assert saved[0].data["driverId"] == accounts["driver"]["id"]
        assert needed(db, "loads", load["id"]).data["status"] == "CONFIRMED"
        assert needed(db, "trips", trip_id).data["status"] == "DELIVERED"
    db_call(verify)
    assert sync(client, ratings=[{**rating, "id": "RT-duplicate", "stars": 2}]).status_code == 409
    assert sync(client, ratings=[{**rating, "stars": 2}]).status_code == 409
    db_call(verify)
