import pytest

from app.core.security import iso
from app.services.records import needed, put

from .conftest import db_call, login, result, rpc
from .test_workflow import fixtures, sync


@pytest.mark.parametrize(
    "actor,assigned,expected",
    [
        ("carrier", None, 403),
        ("carrier", "driver", 403),
        ("carrier", "carrier", 200),
        ("driver", "driver", 200),
    ],
)
def test_execution_permissions(client, accounts, actor, assigned, expected):
    load, truck, match = fixtures(accounts)
    login(client, "carrier")
    result(sync(client, trucks=[truck]))
    driver_id = accounts[assigned]["id"] if assigned else None

    def seed(db):
        vehicle = needed(db, "trucks", truck["id"])
        vehicle.data = {**vehicle.data, "driverId": driver_id, "status": "RESERVED"}
        put(db, "loads", {**load, "status": "CONFIRMED"}, load["ownerId"])
        put(db, "matches", {**match, "status": "CONFIRMED"}, load["ownerId"])
        put(
            db,
            "trips",
            dict(
                id="TP-run",
                matchId=match["id"],
                status="SCHEDULED",
                events=[],
                progressPct=0,
                assignedDriverId=driver_id,
                dispatchStatus="ASSIGNED" if assigned else "NEEDS_DRIVER",
            ),
            load["ownerId"],
        )
        if assigned:
            put(
                db,
                "dispatches",
                dict(
                    id="DP-run",
                    tripId="TP-run",
                    truckId=truck["id"],
                    driverId=driver_id,
                    status="ACCEPTED",
                    loadId=load["id"],
                    carrierId=truck["transporterId"],
                    offeredAt=iso(),
                ),
                truck["transporterId"],
            )

    db_call(seed)
    login(client, actor)
    advance = rpc(client, "commands.advanceTrip", {"loadId": load["id"], "tripId": "TP-run"}, True)
    assert advance.status_code == expected, advance.text
    position = client.post(
        "/api/v1/tracking/trips/TP-run/positions", json=dict(lat=-26.2, lng=28.04, recordedAt=iso())
    )
    assert position.status_code == expected, position.text
    if expected == 403:
        for action, fields in [
            ("reportIncident", dict(kind="BREAKDOWN", description="Engine issue")),
            ("cancelTrip", dict(reason="Schedule change", truckId=truck["id"])),
        ]:
            response = rpc(client, "commands." + action, {"loadId": load["id"], **fields}, True)
            assert response.status_code == 403, response.text
        assert result(rpc(client, "snapshot.load"))["trips"][0]["status"] == "SCHEDULED"
