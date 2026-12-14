"""Execution rights are tied to a specific accepted dispatch."""

from sqlalchemy import select

from app.core.errors import require
from app.db.models import MODELS


def require_trip_driver(db, party, trip, truck):
    require(
        party.id == truck.get("driverId") == trip.get("assignedDriverId")
        and (
            party.data["role"] == "DRIVER"
            or (party.data["role"] == "TRANSPORTER" and party.id == truck["transporterId"])
        ),
        "Only the assigned driver can update this trip. Use trip messages to contact the driver.",
        403,
    )
    dispatch = MODELS["dispatches"]
    accepted = db.scalar(
        select(dispatch.id).where(
            dispatch.trip_id == trip["id"],
            dispatch.truck_id == truck["id"],
            dispatch.data["driverId"].as_string() == party.id,
            dispatch.data["status"].as_string() == "ACCEPTED",
        )
    )
    require(
        trip.get("dispatchStatus") == "ASSIGNED" and accepted,
        "The assigned driver must accept this dispatch first",
        409,
    )
