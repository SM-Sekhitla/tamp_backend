import base64
import json
import secrets

from app.api.deps import is_admin
from app.core.errors import require
from app.core.security import now, token_hash
from app.db.models import Organisation, User
from app.services.domain import snapshot
from app.services.records import get, needed, rows


def link(db, party, load_id):
    visible = snapshot(db, party)
    require(any(item["id"] == load_id for item in visible["loads"]), "Load not found", 404)
    load = needed(db, "loads", load_id).data
    associated = any(
        m["loadId"] == load_id and m["status"] == "CONFIRMED" for m in visible["matches"]
    )
    require(load["ownerId"] == party.id or is_admin(party) or associated)
    payload = (
        base64.urlsafe_b64encode(json.dumps([load_id, int(now().timestamp()) + 7 * 86400]).encode())
        .decode()
        .rstrip("=")
    )
    return {"token": payload + "." + token_hash("tracking:" + payload)}


def view(db, token):
    try:
        payload, signature = token.split(".")
        require(
            secrets.compare_digest(signature, token_hash("tracking:" + payload)),
            "Tracking link invalid",
            404,
        )
        load_id, expiry = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        require(expiry > now().timestamp(), "Tracking link expired", 404)
    except (ValueError, TypeError):
        from app.core.errors import AppError

        raise AppError("Tracking link invalid", 404)
    load = needed(db, "loads", load_id).data
    match = next(
        (
            r.data
            for r in rows(db, "matches")
            if r.data["loadId"] == load_id and r.data["status"] == "CONFIRMED"
        ),
        None,
    )
    trip = next(
        (r.data for r in rows(db, "trips") if match and r.data["matchId"] == match["id"]), None
    )
    vehicle = None
    truck = get(db, "trucks", match["truckPostingId"]) if match and trip else None
    if truck:
        org = db.get(Organisation, truck.organisation_id) if truck.organisation_id else None
        carrier = db.get(User, truck.owner_id) if not org and truck.owner_id else None
        vehicle = {
            key: truck.data.get(key) for key in ("registration", "make", "model", "bodyType")
        }
        vehicle["companyName"] = (
            org.name if org else carrier.data.get("companyName") if carrier else None
        )

    # Public links expose only shipment milestones and vehicle identification.

    return {
        "vehicle": vehicle,
        "loads": [
            {
                k: v
                for k, v in load.items()
                if k
                in (
                    "id",
                    "origin",
                    "destination",
                    "weightKg",
                    "cargoType",
                    "deliveryBy",
                    "distanceKm",
                )
            }
        ],
        "matches": [
            {
                "id": match["id"],
                "loadId": load_id,
                "truckPostingId": match["truckPostingId"],
                "status": "CONFIRMED",
            }
        ]
        if match
        else [],
        "trips": [
            {
                **{
                    k: v
                    for k, v in trip.items()
                    if k in ("id", "matchId", "status", "progressPct", "etaAt")
                },
                "hasLivePosition": bool(trip.get("livePosition")),
                "events": [
                    {k: v for k, v in e.items() if k in ["status", "at"]} for e in trip["events"]
                ],
            }
        ]
        if trip
        else [],
        "trucks": [],
        "parties": [],
    }
