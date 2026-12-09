"""Two-party, conditional future freight reservations. All writes share lock_domain."""

import hashlib
import json
from datetime import timedelta

from sqlalchemy import or_, select

from app.core.errors import AppError, require
from app.core.security import iso, new_id, now
from app.db.models import MODELS, Party, ReturnLoadReservation
from app.services.matching import dt, matching_config
from app.services.records import needed, put
from app.services.return_loads import preferences, project, recommend

LIVE = {"REQUESTED", "RESERVED"}


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def commercial_terms(load, truck):
    return {
        "load": {
            k: load.get(k)
            for k in (
                "id",
                "ownerId",
                "origin",
                "destination",
                "stops",
                "cargoType",
                "weightKg",
                "volumeM3",
                "transportDimensions",
                "requiredBodyTypes",
                "pickupWindow",
                "deliveryBy",
                "targetRate",
                "trucksRequired",
                "specialRequirements",
            )
        },
        "truck": {
            k: truck.get(k)
            for k in (
                "id",
                "transporterId",
                "registration",
                "bodyType",
                "payloadCapacityKg",
                "volumeCapacityM3",
                "transportDimensions",
            )
        },
    }


def live_rows(db):
    return list(
        db.scalars(select(ReturnLoadReservation).where(ReturnLoadReservation.status.in_(LIVE)))
    )


def reserved_slots(db, load_id, exclude=None):
    return sum(
        r.id != exclude and not r.data.get("confirmedMatchId")
        for r in db.scalars(
            select(ReturnLoadReservation).where(
                ReturnLoadReservation.load_id == load_id, ReturnLoadReservation.status == "RESERVED"
            )
        )
    )


def require_slot(db, load, exclude=None):
    matches = MODELS["matches"]
    own = db.get(ReturnLoadReservation, exclude) if exclude else None
    selected = sum(
        m.id != (own.data.get("confirmedMatchId") if own else None)
        and m.data.get("status") in {"ACCEPTED", "CONFIRMED"}
        for m in db.scalars(select(matches).where(matches.load_id == load["id"]))
    )
    require(
        selected + reserved_slots(db, load["id"], exclude)
        < max(1, int(load.get("trucksRequired") or 1)),
        "All truck slots for this load are already allocated",
        409,
    )


def authorise(db, party, row):
    org = db.info.get("active_organisation_id")
    require(
        org and org in {row.supplier_id, row.organisation_id},
        "This return reservation belongs to another organisation",
        403,
    )
    return org


def announce(db, row, title, detail, *, event_key=None, warning=False):
    """Persist tenant inbox delivery and its receipt in the same transaction.

    lock_domain serialises reservation writers. A receipt prevents worker/retry
    duplicates, independently of whether recipients have read their inbox rows.
    """
    from app.services.notifications import notify_organisation

    event_key = event_key or f"{row.status}:{len(row.data.get('history', []))}"
    receipts = dict(row.data.get("notificationDeliveries", {}))
    event = dict(receipts.get(event_key, {}))
    for org in sorted({row.supplier_id, row.organisation_id}):
        if org in event:
            continue
        count = notify_organisation(
            db,
            org,
            title=({
                "Return-load request": "Transporter offer received",
                "Return-load reservation cancelled": "Transporter offer cancelled",
                "Return load reserved": "Transporter offer approved",
                "Return load ready for dispatch": "Shipment ready for dispatch",
                "Return load needs review": "Transporter offer needs review",
                "Return pickup at risk": "Shipment pickup at risk",
            }.get(title, title) if org == row.organisation_id else title),
            detail=f"{row.data.get('registration', 'Truck')} · {detail}",
            subject_type="RETURN_DISPATCH" if row.status == "ACTIVATED" else "RETURN_RESERVATION",
            subject_id=row.data.get("activatedTripId", row.id)
            if row.status == "ACTIVATED"
            else row.id,
            tone="warning" if warning else "info",
            role_ids={
                "ROLE-TRANSPORTER",
                "ROLE-DISPATCHER",
                "ROLE-FREIGHT-OWNER",
                "ROLE-CARGO-OPERATOR",
            },
        )
        event[org] = {
            "channel": "IN_APP",
            "status": "STORED" if count else "NO_RECIPIENTS",
            "recipientCount": count,
            "at": iso(),
        }
    receipts[event_key] = event
    row.data = {**row.data, "notificationDeliveries": receipts}


def warn_delay(db, row, parent):
    """One early warning per reservation, before final eligibility may fail."""
    if parent.get("status") in {"COMPLETED", "CANCELLED"}:
        return
    source_match = needed(db, "matches", parent["matchId"]).data
    source = needed(db, "loads", source_match["loadId"]).data
    finish = max(dt(source["deliveryBy"]), dt(parent.get("etaAt") or source["deliveryBy"]))
    ready = max(finish + timedelta(minutes=row.data["preferences"]["turnaroundMinutes"]), now())
    from app.services.return_routing import cached_route

    road = cached_route(db, source["destination"], row.data["planning"]["origin"])
    arrival = ready + timedelta(minutes=road["durationMin"])
    closes = dt(row.data["planning"]["pickupWindow"]["to"])
    remaining = int((closes - arrival).total_seconds() // 60)
    incident = parent.get("operationalStatus") in {"DELAYED", "ACTION_REQUIRED"}
    if remaining > 30 and not incident:
        return
    detail = (
        f"Estimated next-pickup arrival is {-remaining} minutes after the window closes."
        if remaining < 0
        else f"Only {remaining} minutes of estimated pickup buffer remain."
        if remaining <= 30
        else "The current trip has an operational delay alert."
    )
    announce(
        db,
        row,
        "Return pickup at risk",
        detail
        + " Review the reservation in Engagements / Matches & Offers. Times are planning estimates.",
        event_key="PICKUP_RISK",
        warning=True,
    )


def record(db, row, party, event, detail):
    from app.services.domain import audit

    row.data = {
        **row.data,
        "updatedAt": iso(),
        "history": [
            *row.data.get("history", []),
            {
                "event": event,
                "at": iso(),
                "byUserId": party.id if party else None,
                "detail": detail,
            },
        ],
    }
    if party:
        audit(db, party, event, "LOAD", row.load_id, detail)


def payload(row):
    return {
        **row.data,
        "id": row.id,
        "status": row.status,
        "truckId": row.truck_id,
        "loadId": row.load_id,
        "parentTripId": row.parent_trip_id,
        "supplierId": row.supplier_id,
        "organisationId": row.organisation_id,
    }


def live_route(db, row):
    from app.services.return_routing import cached_route

    return cached_route(
        db, row.data["planning"]["projection"]["location"], row.data["planning"]["origin"]
    )


def listing(db, party):
    org = db.info.get("active_organisation_id")
    require(org, "Choose an organisation first", 403)
    return [
        {**payload(r), "incoming": org == r.organisation_id, "liveRoute": live_route(db, r)}
        for r in db.scalars(
            select(ReturnLoadReservation)
            .where(
                or_(
                    ReturnLoadReservation.supplier_id == org,
                    ReturnLoadReservation.organisation_id == org,
                )
            )
            .order_by(ReturnLoadReservation.created_at.desc())
            .limit(200)
        )
    ]


def completion_projection(parent, source, pref, current):
    completion = next(
        (event.get("at") for event in reversed(parent.get("events", []))
         if event.get("status") == "COMPLETED" and event.get("at")), None,
    )
    require(completion, "Actual delivery completion time is missing", 409)
    finish = dt(completion)
    return {
        "readyAt": max(finish + timedelta(minutes=pref["turnaroundMinutes"]), current).isoformat(),
        "completedAt": finish.isoformat(),
        "location": source["destination"],
        "basis": "ACTUAL_COMPLETION",
    }


def check_live(db, row, *, completed=False):
    load = needed(db, "loads", row.load_id, True).data
    truck_record = needed(db, "trucks", row.truck_id, True)
    require(
        truck_record.organisation_id == row.supplier_id,
        "Truck organisation changed; review the reservation",
        409,
    )
    require(
        needed(db, "loads", row.load_id).organisation_id == row.organisation_id,
        "Load organisation changed; review the reservation",
        409,
    )
    truck = truck_record.data
    from app.services.fleet import with_vehicle_verification

    truck = with_vehicle_verification(db, truck)
    parent = needed(db, "trips", row.parent_trip_id).data
    require(load["status"] in {"POSTED", "MATCHED"} or
            (load["status"] == "CONFIRMED" and row.data.get("confirmedMatchId")),
            "The next load is no longer open", 409)
    require(
        commercial_terms(load, truck) == row.data["commercialTerms"],
        "Load or vehicle terms changed; review a new return-load request",
        409,
    )
    require(
        truck["status"] not in {"EXPIRED"} and (truck["status"] != "OFFLINE" or completed),
        "Truck is offline",
        409,
    )
    source_match = needed(db, "matches", parent["matchId"]).data
    source = needed(db, "loads", source_match["loadId"]).data
    require(
        source_match["truckPostingId"] == row.truck_id, "The original truck allocation changed", 409
    )
    require(
        parent["status"] != "CANCELLED" and source["status"] != "CANCELLED",
        "The original trip was cancelled; review the return load",
        409,
    )
    pref = row.data["preferences"]
    if completed:
        require(parent["status"] == "COMPLETED", "The current trip has not finished", 409)
        # Completion evidence is authoritative; never use an earlier projected deadline.
        projection = completion_projection(parent, source, pref, now())
    else:
        projection = project(parent, source, truck, pref, now())
        require(projection is not None, "The current delivery estimate needs updating", 409)
    operator, owner = db.get(Party, truck["transporterId"]), db.get(Party, load["ownerId"])
    require(
        operator
        and owner
        and operator.data.get("verification") == owner.data.get("verification") == "VERIFIED"
        and not operator.data.get("suspended")
        and not owner.data.get("suspended"),
        "Both parties must remain active and verified",
        409,
    )
    from app.services.return_routing import cached_route

    candidate = recommend(
        load,
        truck,
        parent,
        projection,
        pref,
        operator.data,
        owner.data,
        matching_config(db),
        cached_route(db, projection["location"], load["origin"]),
        approved_handover=completed and row.status in {"RESERVED", "NEEDS_REVIEW"}
        and bool(row.data.get("ownerApproval") and row.data.get("transporterApproval")),
    )
    require(candidate, "The return pickup can no longer be met or compliance needs attention", 409)
    match_model, trip_model = MODELS["matches"], MODELS["trips"]
    truck_matches = list(db.scalars(select(match_model).where(match_model.truck_id == truck["id"])))
    other_ids = [m.id for m in truck_matches if m.id != parent["matchId"]]
    require(
        not any(
            t.data["status"] not in {"COMPLETED", "CANCELLED"}
            for t in db.scalars(select(trip_model).where(trip_model.match_id.in_(other_ids)))
        ),
        "Truck has another active trip",
        409,
    )
    require(
        not any(m.data["status"] == "ACCEPTED" for m in truck_matches),
        "Truck has another pending commitment",
        409,
    )
    holds = MODELS["reservations"]
    require(
        not any(
            r.data.get("status") == "RESERVED"
            and r.data.get("loadId") not in {source["id"], load["id"]}
            for r in db.scalars(select(holds).where(holds.truck_id == truck["id"]))
        ),
        "Truck has another reservation",
        409,
    )
    require_slot(db, load, row.id)
    return load, truck, parent, candidate


def propose(db, party, data, request):
    from app.core.client_ip import client_ip
    from app.services.domain import lock_domain
    from app.services.return_loads import list_recommendations

    lock_domain(db)
    org = db.info.get("active_organisation_id")
    existing = db.scalar(
        select(ReturnLoadReservation).where(
            ReturnLoadReservation.truck_id == data.truckId, ReturnLoadReservation.status.in_(LIVE)
        )
    )
    if existing:
        require(
            existing.load_id == data.loadId
            and existing.parent_trip_id == data.parentTripId
            and existing.supplier_id == org
            and existing.data["reviewHash"] == data.reviewHash,
            "This truck already has a return-load request",
            409,
        )
        return payload(existing)
    require(data.agreed, "Review and accept the return-load terms first", 400)
    candidate = next(
        (
            c
            for c in list_recommendations(db, party)["items"]
            if c["truckId"] == data.truckId
            and c["loadId"] == data.loadId
            and c["tripId"] == data.parentTripId
        ),
        None,
    )
    require(
        candidate and candidate["reviewHash"] == data.reviewHash,
        "This recommendation changed. Refresh and review it again",
        409,
    )
    truck_row, load_row = (
        needed(db, "trucks", data.truckId, True),
        needed(db, "loads", data.loadId, True),
    )
    require(
        truck_row.organisation_id == org
        and load_row.organisation_id
        and load_row.organisation_id != org,
        "Choose a load from another organisation",
        403,
    )
    require(
        candidate.get("rate") and candidate["rate"]["amount"] > 0,
        "The freight owner must set a rate first",
        409,
    )
    require_slot(db, load_row.data)
    terms = {
        "commercialTerms": commercial_terms(load_row.data, truck_row.data),
        "planning": candidate,
        "preferences": preferences(db, data.truckId),
    }
    row = ReturnLoadReservation(
        id=new_id("RR"),
        truck_id=data.truckId,
        load_id=data.loadId,
        parent_trip_id=data.parentTripId,
        supplier_id=org,
        organisation_id=load_row.organisation_id,
        status="REQUESTED",
        created_at=now(),
        data={
            **terms,
            "termsHash": digest(terms),
            "reviewHash": data.reviewHash,
            "registration": truck_row.data["registration"],
            "history": [],
            "transporterApproval": {"byUserId": party.id, "at": iso(), "ip": client_ip(request)},
        },
    )
    db.add(row)
    db.flush()
    check_live(db, row)
    record(
        db, row, party, "RETURN_LOAD_REQUESTED", "Transporter proposed a conditional return load"
    )
    announce(
        db,
        row,
        "Return-load request",
        f"{row.data['registration']} requested the next load. Review it in Matches & Offers.",
    )
    return payload(row)


def respond(db, party, ident, data, request):
    from app.core.client_ip import client_ip
    from app.services.domain import lock_domain

    lock_domain(db)
    row = db.scalar(
        select(ReturnLoadReservation).where(ReturnLoadReservation.id == ident).with_for_update()
    )
    require(row, "Return-load request not found", 404)
    org = authorise(db, party, row)
    require(data.termsHash == row.data["termsHash"], "Terms changed. Refresh and review again", 409)
    if data.action == "cancel":
        require(row.status != "ACTIVATED", "Cancel the operational trip from its load details", 409)
        if row.status == "CANCELLED":
            return payload(row)
        require(data.reason and len(data.reason.strip()) >= 3, "Add a cancellation reason", 400)
        if row.data.get("confirmedMatchId"):
            match = needed(db, "matches", row.data["confirmedMatchId"]).data
            put(db, "matches", {**match, "status": "CANCELLED"})
            if match.get("activeOfferId"):
                offer = needed(db, "match_offers", match["activeOfferId"]).data
                put(db, "match_offers", {**offer, "status": "CANCELLED"})
            load = needed(db, "loads", row.load_id).data
            selected = sum(m.data.get("status") in {"ACCEPTED", "CONFIRMED"}
                           for m in db.scalars(select(MODELS["matches"]).where(MODELS["matches"].load_id == row.load_id)))
            put(db, "loads", {**load, "status": "MATCHED" if selected else "POSTED"})
        row.status = "CANCELLED"
        record(db, row, party, "RETURN_LOAD_CANCELLED", data.reason.strip())
        announce(db, row, "Return-load reservation cancelled", data.reason.strip())
    else:
        require(org == row.organisation_id, "Only the freight owner can approve this request", 403)
        require(data.agreed, "Accept the displayed terms first", 400)
        if row.status in {"RESERVED", "ACTIVATED"}:
            return payload(row)
        require(row.status == "REQUESTED", "Request needs a fresh review", 409)
        parent = needed(db, "trips", row.parent_trip_id).data
        load, truck, parent, candidate = check_live(db, row, completed=parent["status"] == "COMPLETED")
        row.status = "RESERVED"
        row.data = {
            **row.data,
            "ownerApproval": {"byUserId": party.id, "at": iso(), "ip": client_ip(request)},
        }
        prepare_waybill(db, row, load, truck, parent, candidate)
        record(
            db,
            row,
            party,
            "RETURN_LOAD_RESERVED",
            "Both parties approved. Awaiting completion of the current trip.",
        )
        announce(
            db,
            row,
            "Return load reserved",
            "Both parties approved. The next trip activates after the current delivery finishes.",
        )
    db.flush()
    return payload(row)


def prepare_waybill(db, row, load, truck, parent, candidate):
    from app.controllers.commands import business_terms, stable_hash
    if row.data.get("confirmedMatchId"):
        return needed(db, "matches", row.data["confirmedMatchId"]).data
    match_id, offer_id = new_id("MT"), new_id("OF")
    match = {
        "id": match_id,
        "loadId": load["id"],
        "truckPostingId": truck["id"],
        "score": candidate["score"],
        "breakdown": candidate["breakdown"],
        "hardFilterResults": [],
        "status": "CONFIRMED",
        "initiatedBy": "TRANSPORTER",
        "expiresAt": load["pickupWindow"]["to"],
        "createdAt": iso(),
        "agreedRate": row.data["planning"]["rate"],
        "activeOfferId": offer_id,
        "offerRevision": 1,
        "returnReservationId": row.id,
        "parentTripId": parent["id"],
    }
    # Materialise exactly the approved document, not a new set of terms.
    terms = {key: row.data[key] for key in ("commercialTerms", "planning", "preferences")}
    require(
        digest(terms) == row.data["termsHash"], "Approved reservation terms are unavailable", 409
    )
    offer = {
        "id": offer_id,
        "matchId": match_id,
        "revision": 1,
        "terms": terms,
        "termsHash": row.data["termsHash"],
        "businessHash": stable_hash(business_terms(load, truck, match)),
        "status": "CONFIRMED",
        "createdAt": iso(),
        "expiresAt": load["pickupWindow"]["to"],
        "ownerAcceptedAt": row.data["ownerApproval"]["at"],
        "transporterAcceptedAt": row.data["transporterApproval"]["at"],
        "routeQuoteId": None,
    }
    match["termsHash"] = offer["termsHash"]
    put(db, "matches", match, load["ownerId"])
    put(db, "match_offers", offer, load["ownerId"])
    for key, role in (("ownerApproval", "FREIGHT_OWNER"), ("transporterApproval", "TRANSPORTER")):
        approval = row.data[key]
        body = {
            "id": new_id("AC"),
            "matchId": match_id,
            "party": role,
            "byUserId": approval["byUserId"],
            "at": approval["at"],
            "ip": approval["ip"],
            "offerId": offer_id,
            "revision": 1,
            "termsHash": offer["termsHash"],
            "reservationTermsHash": row.data["termsHash"],
            "hash": digest({"approval": approval, "terms": terms}),
        }
        put(db, "acceptances", body, approval["byUserId"])
    selected = sum(
        m.data["status"] == "CONFIRMED"
        for m in db.scalars(
            select(MODELS["matches"]).where(MODELS["matches"].load_id == load["id"])
        )
    )
    put(
        db,
        "loads",
        {
            **load,
            "status": "CONFIRMED"
            if selected >= max(1, int(load.get("trucksRequired") or 1))
            else "MATCHED",
        },
    )
    row.data = {**row.data, "confirmedMatchId": match_id}
    return match


def activate(db, row):
    from app.controllers.commands import create_confirmed_trip

    load, truck, parent, candidate = check_live(db, row, completed=True)
    require(
        row.data.get("ownerApproval") and row.data.get("transporterApproval"),
        "Both approvals are required",
        409,
    )
    actor = db.get(Party, row.data["transporterApproval"]["byUserId"])
    require(actor is not None, "The original approver is unavailable; review this reservation", 409)
    match = prepare_waybill(db, row, load, truck, parent, candidate)
    match_id = match["id"]
    put(db, "trucks", {**truck, "status": "RESERVED"})
    actor = db.get(Party, row.data["transporterApproval"]["byUserId"])
    result = create_confirmed_trip(db, actor, load, truck, match)
    linked_trip = needed(db, "trips", result["tripId"])
    put(
        db,
        "trips",
        {**linked_trip.data, "parentTripId": parent["id"], "returnReservationId": row.id},
    )
    pickup_late = now() > dt(load["pickupWindow"]["to"])
    if pickup_late:
        put(db, "trips", {**needed(db, "trips", result["tripId"]).data,
            "operationalStatus": "ACTION_REQUIRED",
            "returnPickupWarning": "Pickup window has passed. Contact the freight owner to confirm collection before dispatch.",
        })
    row.status = "ACTIVATED"
    row.data = {**row.data, "handover": candidate["projection"], "activatedTripId": result["tripId"], "activatedMatchId": match_id}
    if pickup_late:
        announce(db, row, "Return pickup at risk",
                 "Pickup window has passed. The approved next job is in Dispatch; confirm collection with the freight owner.",
                 event_key="PICKUP_WINDOW_PASSED", warning=True)
    record(db, row, actor, "RETURN_LOAD_ACTIVATED", f"Created independent trip {result['tripId']}")
    announce(
        db,
        row,
        "Return load ready for dispatch",
        f"{truck['registration']} completed its previous trip. Assign or confirm a driver in Dispatch.",
    )


def reconcile(db, parent_trip_id=None):
    from app.services.domain import lock_domain

    lock_domain(db)
    query = select(ReturnLoadReservation).where(
        ReturnLoadReservation.status.in_(LIVE | {"NEEDS_REVIEW"})
    )
    if parent_trip_id:
        query = query.where(ReturnLoadReservation.parent_trip_id == parent_trip_id)
    for row in db.scalars(query.with_for_update()):
        try:
            with db.begin_nested():
                parent = needed(db, "trips", row.parent_trip_id).data
                if row.status == "NEEDS_REVIEW":
                    # Recover only timing failures; never revive cancelled work,
                    # changed terms, compliance failures or withdrawn approvals.
                    timing_errors = {
                        "The current delivery estimate needs updating",
                        "The return pickup can no longer be met or compliance needs attention",
                    }
                    detail = (row.data.get("history") or [{}])[-1].get("detail")
                    if not (parent["status"] == "COMPLETED" and detail in timing_errors
                            and row.data.get("ownerApproval") and row.data.get("transporterApproval")):
                        continue
                if row.status in {"RESERVED", "NEEDS_REVIEW"} and parent["status"] == "COMPLETED":
                    activate(db, row)
                else:
                    warn_delay(db, row, parent)
                    load, truck, parent, candidate = check_live(db, row, completed=parent["status"] == "COMPLETED")
                    if row.status == "RESERVED" and not row.data.get("confirmedMatchId"):
                        prepare_waybill(db, row, load, truck, parent, candidate)
        except AppError as exc:
            row.status = "NEEDS_REVIEW"
            record(db, row, None, "RETURN_LOAD_NEEDS_REVIEW", exc.message)
            announce(db, row, "Return load needs review", exc.message, warning=True)
    db.flush()


def driver_upcoming(db, party):
    """Driver-safe itinerary only; never expose other fleet jobs or prices."""
    from app.services.records import rows
    accepted = {d.data["tripId"] for d in rows(db, "dispatches")
                if d.data.get("driverId") == party.id and d.data.get("status") == "ACCEPTED"}
    parents = {t.id for t in rows(db, "trips")
               if t.data.get("status") not in {"COMPLETED", "CANCELLED"}
               and (t.id in accepted or (t.data.get("assignedDriverId") == party.id
                                        and t.data.get("dispatchStatus") == "ASSIGNED"))}
    return [{"id": r.id, "parentTripId": r.parent_trip_id,
             "registration": r.data["registration"],
             "origin": r.data["planning"]["origin"],
             "destination": r.data["planning"]["destination"],
             "pickupWindow": r.data["planning"]["pickupWindow"]}
            for r in db.scalars(select(ReturnLoadReservation).where(
                ReturnLoadReservation.status == "RESERVED",
                ReturnLoadReservation.parent_trip_id.in_(parents)))]
