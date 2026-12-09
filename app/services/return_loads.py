"""Plan next jobs from confirmation onward; never change the current allocation.

Search around the final delivery, not the live truck position. Each read uses
current posted loads and completion estimates so early and en-route planning
share the same eligibility rules and conditional reservation workflow.
"""

from copy import deepcopy
from datetime import timedelta

from sqlalchemy import or_, select

from app.core.errors import require
from app.core.security import now
from app.db.models import MODELS, Party, PlatformSetting
from app.services.matching import distance, dt, matching_config, score

DEFAULTS = {"enabled": True, "radiusKm": 100, "turnaroundMinutes": 60, "preferredDestination": None}
ACTIVE = {"SCHEDULED", "EN_ROUTE_PICKUP", "AT_PICKUP", "LOADED", "IN_TRANSIT", "AT_DROPOFF"}


def preferences(db, truck_id):
    row = db.get(PlatformSetting, f"return-load:{truck_id}")
    return {**DEFAULTS, **(row.value if row else {})}


def project(trip, load, truck, preference, current):
    # A confirmed SCHEDULED trip is eligible before departure, with no progress
    # or distance-to-destination gate. Terminal trips use normal matching again.
    if trip.get("status", "SCHEDULED") not in ACTIVE:
        return None
    # deliveryBy is a conservative fallback when no operational ETA is available.
    completion = load.get("deliveryBy")
    # Operational ETA can describe a pickup or intermediate stop. Never use it
    # to bring final completion forward ahead of the declared delivery deadline.
    if completion and trip.get("etaAt"):
        completion = max(dt(completion), dt(trip["etaAt"])).isoformat()
    if not completion:
        return None
    finish = dt(completion)
    if finish < current:
        return None  # Overdue ETA must be refreshed before promising next availability.
    ready = max(
        finish + timedelta(minutes=preference["turnaroundMinutes"]), dt(truck["availableFrom"])
    )
    if not truck.get("alwaysAvailable") and ready > dt(truck["availableTo"]):
        return None
    return {
        "readyAt": ready.isoformat(),
        "location": load["destination"],
        "basis": "CONSERVATIVE_DELIVERY_ESTIMATE",
    }


def recommend(load, truck, trip, projection, preference, operator, owner, config, road=None, exclusions=None, *, approved_handover=False):
    def excluded(code, message):
        if exclusions is not None:
            exclusions.append({"code": code, "message": message})
        return None

    km = distance(projection["location"], load["origin"])
    # Deterministic planning estimate, explicitly returned to callers as approximate.
    travel_minutes = km / 50 * 60
    if road:
        km, travel_minutes = road["distanceKm"], road["durationMin"]
    arrival = dt(projection["readyAt"]) + timedelta(minutes=travel_minutes)
    if km > preference["radiusKm"]:
        return excluded("PICKUP_RADIUS", "Next pickup is outside this truck’s return-load radius.")
    if not approved_handover and arrival > dt(load["pickupWindow"]["to"]):
        return excluded("PICKUP_TIMING", "Estimated availability after the current delivery, turnaround and travel is later than the next pickup window closes.")
    projected = deepcopy(truck)
    if truck.get("alwaysAvailable"):
        projected["availableTo"] = max(dt(truck["availableTo"]), dt(load["deliveryBy"])).isoformat()
    projected.update(
        status="AVAILABLE",
        currentLocation=projection["location"],
        availableFrom=arrival.isoformat(),
    )
    destination = preference.get("preferredDestination")
    if destination:
        projected["preferredLanes"] = [
            {
                "origin": projection["location"]["label"],
                "destination": destination["label"],
                "originPlace": projection["location"],
                "destinationPlace": destination,
            }
        ]
    if load.get("volumeM3") and (truck.get("volumeCapacityM3") or 0) < load["volumeM3"]:
        return excluded("VOLUME", "Declared cargo volume exceeds the truck’s volume capacity.")
    # An already approved job may enter dispatch late, with a warning. Do not
    # rewrite its contractual window or bypass equipment/compliance checks.
    scoring_load = deepcopy(load)
    if approved_handover:
        scoring_load["pickupWindow"]["to"] = max(
            arrival, dt(load["pickupWindow"]["to"])
        ).isoformat()
    result = score(
        scoring_load,
        projected,
        operator,
        owner,
        {**config, "maxPickupRadiusKm": min(config["maxPickupRadiusKm"], preference["radiusKm"])},
    )
    if not result["passed"]:
        failed = ", ".join(rule["label"] for rule in result["hardFilterResults"] if not rule["passed"])
        return excluded("VEHICLE_REQUIREMENTS", "Vehicle or company requirements not met: " + failed + ".")
    if not approved_handover and result["score"] < config["minimumScore"]:
        return excluded("MINIMUM_SCORE", f"Match score {result['score']:g}/100 is below the platform minimum of {config['minimumScore']:g}/100.")
    if dt(load["deliveryBy"]) > dt(projected["availableTo"]):
        return excluded("AVAILABILITY_END", "The next delivery ends after the truck’s availability window.")
    from app.services.return_reservations import commercial_terms, digest

    review_hash = digest(
        {
            "terms": commercial_terms(load, truck),
            "parentTripId": trip["id"],
            "projection": projection,
            "preferences": preference,
            "road": {
                "distanceKm": km,
                "durationMin": travel_minutes,
                "provider": road["provider"] if road else "estimated",
            },
        }
    )
    return {
        "reviewHash": review_hash,
        "id": f"{trip['id']}:{load['id']}",
        "tripId": trip["id"],
        "parentTripStatus": trip.get("status", "SCHEDULED"),
        "planningPhase": "BEFORE_DEPARTURE" if trip.get("status", "SCHEDULED") == "SCHEDULED" else "DURING_JOURNEY",
        "truckId": truck["id"],
        "registration": truck["registration"],
        "loadId": load["id"],
        "origin": load["origin"],
        "destination": load["destination"],
        "pickupWindow": load["pickupWindow"],
        "rate": load.get("targetRate"),
        "score": result["score"],
        "breakdown": result["breakdown"],
        "projection": projection,
        "emptyKm": km,
        "travelMinutes": round(travel_minutes),
        "estimatedPickupArrival": arrival.isoformat(),
        "planningEstimate": not road or road["provider"] == "estimated",
        "routeProvider": road["provider"] if road else "estimated",
        "routeCheckedAt": road.get("checkedAt") if road else None,
        "trafficAware": False,
        "pickupBufferMinutes": int(
            (dt(load["pickupWindow"]["to"]) - arrival).total_seconds() // 60
        ),
    }


def list_recommendations(db, party):
    org = db.info.get("active_organisation_id")
    require(org, "Choose an organisation first", 403)
    truck_model = MODELS["trucks"]
    trucks = [
        r.data for r in db.scalars(select(truck_model).where(truck_model.organisation_id == org))
    ]
    truck_ids = [t["id"] for t in trucks]
    if not truck_ids:
        return {"items": [], "total": 0, "trucks": [], "generatedAt": now().isoformat()}
    match_model, trip_model = MODELS["matches"], MODELS["trips"]
    matches = (
        {
            r.id: r.data
            for r in db.scalars(select(match_model).where(match_model.truck_id.in_(truck_ids)))
        }
        if truck_ids
        else {}
    )
    trips = (
        [
            {
                **r.data,
                "truckId": matches[r.match_id]["truckPostingId"],
                "loadId": matches[r.match_id]["loadId"],
            }
            for r in db.scalars(select(trip_model).where(trip_model.match_id.in_(list(matches))))
        ]
        if matches
        else []
    )
    preference_rows = (
        {
            r.key: r.value
            for r in db.scalars(
                select(PlatformSetting).where(
                    PlatformSetting.key.in_([f"return-load:{t}" for t in truck_ids])
                )
            )
        }
        if truck_ids
        else {}
    )
    reservations_model = MODELS["reservations"]
    reservations = (
        [
            r.data
            for r in db.scalars(
                select(reservations_model).where(reservations_model.truck_id.in_(truck_ids))
            )
        ]
        if truck_ids
        else []
    )
    load_model = MODELS["loads"]
    loads = {
        r.id: r.data
        for r in db.scalars(
            select(load_model).where(
                or_(
                    load_model.id.in_([t["loadId"] for t in trips]),
                    load_model.data["status"].as_string() == "POSTED",
                )
            )
        )
    }
    party_ids = {t["transporterId"] for t in trucks} | {load["ownerId"] for load in loads.values()}
    parties = {p.id: p.data for p in db.scalars(select(Party).where(Party.id.in_(party_ids)))}
    config = matching_config(db)
    current = now()
    from app.services.return_reservations import live_rows

    future_rows = live_rows(db)
    future_trucks = {r.truck_id for r in future_rows}
    from collections import Counter

    future_slots = Counter(r.load_id for r in future_rows if r.status == "RESERVED" and not r.data.get("confirmedMatchId"))
    results, fleet = [], []
    diagnostics = []
    for truck in trucks:
        pref = {**DEFAULTS, **preference_rows.get(f"return-load:{truck['id']}", {})}
        fleet.append(
            {"id": truck["id"], "registration": truck["registration"], "preferences": pref}
        )
        commitments = [t for t in trips if t["truckId"] == truck["id"] and t["status"] in ACTIVE]
        diagnostic = {"truckId": truck["id"], "registration": truck["registration"], "reasons": [], "eligibleCount": 0}
        diagnostics.append(diagnostic)
        reasons = diagnostic["reasons"]
        if truck["id"] in future_trucks:
            reasons.append({"code": "FUTURE_RESERVATION", "message": "This truck already has a future return-load request or reservation. Check Future return loads or its history."})
            continue
        if not pref["enabled"]:
            reasons.append({"code": "DISABLED", "message": "Return-load suggestions are disabled in this truck’s preferences."})
            continue
        if truck.get("status") in {"OFFLINE", "EXPIRED"}:
            reasons.append({"code": "TRUCK_UNAVAILABLE", "message": "This truck is offline or its posting has expired."})
            continue
        if len(commitments) != 1:
            reasons.append({"code": "TRIP_COMMITMENTS", "message": "This truck needs exactly one scheduled or ongoing freight trip. No trip or multiple unfinished trips prevent return-load planning."})
            continue
        trip = commitments[0]
        diagnostic["parentTripStatus"] = trip["status"]
        if any(
            r["truckId"] == truck["id"]
            and r.get("status") == "RESERVED"
            and r.get("loadId") != trip["loadId"]
            for r in reservations
        ):
            reasons.append({"code": "OTHER_RESERVATION", "message": "This truck has another reserved load in addition to its current trip."})
            continue
        current_load = loads.get(trip["loadId"])
        if not current_load:
            reasons.append({"code": "CURRENT_LOAD_MISSING", "message": "The current trip’s shipment is unavailable. Ask your administrator to review its allocation."})
            continue
        diagnostic["currentDeliveryBy"] = current_load.get("deliveryBy")
        projection = project(trip, current_load, truck, pref, current)
        if not projection:
            reasons.append({"code": "COMPLETION_ESTIMATE", "message": "The current delivery deadline is missing, overdue, or outside the truck’s availability. Update the current shipment’s delivery schedule before planning the next job."})
            continue
        diagnostic["readyAt"] = projection["readyAt"]
        diagnostic["turnaroundMinutes"] = pref["turnaroundMinutes"]
        candidate_count = 0
        for load in loads.values():
            if load["id"] == current_load["id"] or load["status"] != "POSTED":
                continue
            candidate_count += 1
            if future_slots[load["id"]] >= max(1, int(load.get("trucksRequired") or 1)):
                reasons.append({"code": "LOAD_RESERVED", "message": "All required future slots on a posted load are already reserved."})
                continue
            if load.get("organisationId") == org or load["ownerId"] == truck["transporterId"]:
                reasons.append({"code": "OWN_COMPANY", "message": "Loads posted by this truck’s own company are not marketplace return-load recommendations."})
                continue
            if any(
                m["loadId"] == load["id"]
                and m["truckPostingId"] == truck["id"]
                and m.get("status") in {"REJECTED", "DECLINED", "ACCEPTED", "CONFIRMED"}
                for m in matches.values()
            ):
                reasons.append({"code": "EXISTING_DECISION", "message": "A posted load already has an accepted, confirmed, declined or rejected match with this truck. Review its existing engagement."})
                continue
            owner = parties.get(load["ownerId"], {})
            operator = parties.get(truck["transporterId"], {})
            from app.services.return_routing import cached_route

            candidate = recommend(
                load,
                truck,
                trip,
                projection,
                pref,
                operator,
                owner,
                config,
                cached_route(db, projection["location"], load["origin"]),
                exclusions=reasons,
            )
            if candidate:
                # Publish only the details required to review the recommendation.
                results.append(candidate)
                diagnostic["eligibleCount"] += 1
        if not candidate_count:
            reasons.append({"code": "NO_POSTED_LOADS", "message": "There are no other posted loads to compare yet."})
    # Aggregate explanations without exposing rejected loads or other companies’ private records.
    for diagnostic in diagnostics:
        grouped = {}
        for reason in diagnostic["reasons"]:
            key = (reason["code"], reason["message"])
            grouped.setdefault(key, {**reason, "count": 0})["count"] += 1
        diagnostic["reasons"] = list(grouped.values())[:20]
    results.sort(key=lambda item: (-item["score"], item["emptyKm"], item["loadId"]))
    return {
        "items": results[:100],
        "total": len(results),
        "diagnostics": diagnostics,
        "trucks": fleet,
        "generatedAt": current.isoformat(),
    }
