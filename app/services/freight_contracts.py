"""Company-isolated planning agreements, without synthetic loads or capacity holds."""

import hashlib
import json

from sqlalchemy import func, or_, select

from app.api.deps import is_admin
from app.core.errors import require
from app.core.security import iso, new_id, now
from app.db.models import FreightContract, Organisation, OrganisationMembership
from app.services.domain import audit, lock_domain
from app.services.rbac import require_permission


def actor(db, party, write=False):
    require_permission(db, party, "loads.manage" if write else "loads.read")
    org = db.info.get("active_organisation_id")
    require(org, "Choose an organisation first", 403)
    if is_admin(party) and not write:
        require_permission(db, party, "platform.admin")
        return org
    require(
        db.scalar(
            select(OrganisationMembership.id).where(
                OrganisationMembership.user_id == party.id,
                OrganisationMembership.organisation_id == org,
                OrganisationMembership.status == "ACTIVE",
            )
        ),
        "Active organisation membership required",
        403,
    )
    organisation = db.get(Organisation, org)
    require(
        party.data.get("role") == "FREIGHT_OWNER"
        and organisation
        and organisation.type in {"FREIGHT_OWNER", "CARGO_OWNER", "BROKER"},
        "This workspace belongs to Freight Owner teams",
        403,
    )
    if write:
        require(
            party.data.get("verification") == "VERIFIED" and not party.data.get("suspended"),
            "Verify your account before changing contracts",
            403,
        )
    return org


def render(db, row, detail=True):
    organisation = db.get(Organisation, row.organisation_id)
    value = {key: val for key, val in row.data.items() if key not in ("history", "requestHash")}
    return {
        "driversPerTruck": 1,
        **value,
        "id": row.id,
        "organisationId": row.organisation_id,
        "companyName": organisation.name if organisation else "Freight Owner",
        "status": row.status,
        "revision": row.revision,
        "createdAt": row.created_at.isoformat(),
        "updatedAt": row.updated_at.isoformat(),
        **({"history": row.data["history"]} if detail else {}),
    }


def scoped(db, party, ident, write=False):
    org = actor(db, party, write)
    row = db.get(FreightContract, ident)
    require(
        row and (row.organisation_id == org or (is_admin(party) and not write)),
        "Contract not found",
        404,
    )
    return row


def listing(db, party, q, status, offset, limit):
    org = actor(db, party)
    query = select(FreightContract)
    if not is_admin(party):
        query = query.where(FreightContract.organisation_id == org)
    if status:
        query = query.where(FreightContract.status == status)
    if q:
        # Escape SQL wildcard characters so searches are literal.
        term = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        query = query.where(
            or_(
                FreightContract.id.ilike(term, escape="\\"),
                FreightContract.data["title"].as_string().ilike(term, escape="\\"),
            )
        )
    total = db.scalar(select(func.count()).select_from(query.subquery()))
    rows = db.scalars(
        query.order_by(FreightContract.updated_at.desc(), FreightContract.id)
        .offset(offset)
        .limit(limit)
    )
    return {
        "items": [render(db, row, False) for row in rows],
        "total": total,
        "offset": offset,
        "limit": limit,
    }


def terms(payload):
    return payload.model_dump(mode="json", exclude={"requestId", "revision"})


def create(db, party, payload):
    org = actor(db, party, True)
    lock_domain(db)
    data = terms(payload)
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    previous = db.scalar(
        select(FreightContract).where(
            FreightContract.organisation_id == org,
            FreightContract.request_id == str(payload.requestId),
        )
    )
    if previous:
        legacy_fingerprint = hashlib.sha256(
            json.dumps(
                {key: val for key, val in data.items() if key != "driversPerTruck"}, sort_keys=True
            ).encode()
        ).hexdigest()
        require(
            previous.data["requestHash"] == fingerprint
            or (
                payload.driversPerTruck == 1 and previous.data["requestHash"] == legacy_fingerprint
            ),
            "This request was already used for different terms. Start a new contract.",
            409,
        )
        return render(db, previous)
    at = now()
    row = FreightContract(
        id=new_id("CT"),
        organisation_id=org,
        created_by=party.id,
        request_id=str(payload.requestId),
        status="DRAFT",
        revision=1,
        created_at=at,
        updated_at=at,
        data={
            **data,
            "requestHash": fingerprint,
            "history": [{"event": "CREATED", "at": iso(), "revision": 1}],
        },
    )
    db.add(row)
    db.flush()
    audit(
        db,
        party,
        "CONTRACT_CREATED",
        "FREIGHT_CONTRACT",
        row.id,
        "Private freight contract draft created",
    )
    return render(db, row)


def update(db, party, ident, payload, archive=False):
    lock_domain(db)
    row = scoped(db, party, ident, True)
    require(
        row.revision == payload.revision,
        "This contract changed. Refresh and review the latest version before saving.",
        409,
    )
    require(row.status == "DRAFT", "Archived contracts cannot be changed", 409)
    row.revision += 1
    row.updated_at = now()
    event = {"event": "ARCHIVED" if archive else "UPDATED", "at": iso(), "revision": row.revision}
    if archive:
        row.status = "ARCHIVED"
        event["reason"] = payload.reason
    row.data = {
        **row.data,
        **({} if archive else terms(payload)),
        "history": [*row.data["history"], event],
    }
    audit(
        db,
        party,
        "CONTRACT_" + event["event"],
        "FREIGHT_CONTRACT",
        row.id,
        payload.reason if archive else "Draft terms updated",
    )
    db.flush()
    return render(db, row)


def recommendations(db, party, ident, payload):
    from datetime import date, datetime, time, timedelta
    from zoneinfo import ZoneInfo

    from app.db.models import Party
    from app.services.matching import fleet_recommendations, matching_config, score
    from app.services.records import rows

    row = scoped(db, party, ident)
    require(row.status == "DRAFT", "Archived contracts cannot be matched", 409)
    terms = row.data
    zone = ZoneInfo("Africa/Johannesburg")
    start = max(date.fromisoformat(terms["startsOn"]), now().astimezone(zone).date())
    end = date.fromisoformat(terms["endsOn"])
    require(
        (end - start).days <= 3660, "Shorten the contract date range to preview availability", 422
    )
    windows = []
    while start <= end:
        if start.weekday() in terms["weekdays"]:
            pickup = datetime.combine(start, time.fromisoformat(terms["pickupTime"]), zone)
            if pickup >= now():
                windows.append(
                    {
                        "from": pickup.isoformat(),
                        "to": (pickup + timedelta(hours=payload.pickupWindowHours)).isoformat(),
                    }
                )
        start += timedelta(days=1)
    require(windows, "No future service dates remain in this contract", 422)
    require(len(windows) <= 366, "Preview contracts with at most 366 service dates", 422)
    config = matching_config(db)
    parties = {p.id: {**p.data, "id": p.id} for p in db.scalars(select(Party))}
    results, excluded = [], []
    for record in rows(db, "trucks"):
        truck = record.data
        operator = parties.get(truck.get("transporterId"))
        if not operator or truck.get("payloadCapacityKg", 0) <= 0:
            continue
        if truck.get("bodyType") not in terms["bodyTypes"]:
            continue
        checks = [
            score(
                {
                    "origin": terms["origin"],
                    "destination": terms["destination"],
                    "cargoType": terms["cargoType"],
                    "weightKg": payload.weightKg,
                    "pickupWindow": window,
                },
                truck,
                operator,
                party.data,
                config,
            )
            for window in windows
        ]
        failed = sorted(
            {f["label"] for check in checks for f in check["hardFilterResults"] if not f["passed"]}
        )
        if failed:
            excluded.append(
                {
                    "truckId": truck["id"],
                    "registration": truck.get("registration", ""),
                    "reasons": failed,
                }
            )
            continue
        result = min(checks, key=lambda item: item["score"])
        results.append(result)
    minimum = config["minimumScore"]
    plan = fleet_recommendations(results, terms["requiredVehicles"], minimum)
    candidates = []
    for item in results:
        metadata = plan["metadata"].get(item["truck"]["id"])
        if not metadata:
            continue
        truck, operator = item["truck"], item["operator"]
        candidates.append(
            {
                "truckId": truck["id"],
                "registration": truck.get("registration", ""),
                "bodyType": truck["bodyType"],
                "payloadCapacityKg": truck["payloadCapacityKg"],
                "companyName": operator.get("companyName", "Transporter"),
                "score": item["score"],
                "breakdown": item["breakdown"],
                **metadata,
            }
        )
    candidates.sort(key=lambda item: (item["fleetPlanRank"] or 100000, -item["score"]))
    return {
        "revision": row.revision,
        "required": plan["required"],
        "covered": plan["covered"],
        "shortfall": plan["required"] - plan["covered"],
        "serviceDates": len(windows),
        "driversRequired": terms["requiredVehicles"] * terms.get("driversPerTruck", 1),
        "candidates": candidates,
        "excluded": excluded,
        "previewOnly": True,
    }


def publish(db, party, ident, payload):
    from datetime import date

    lock_domain(db)
    row = scoped(db, party, ident, True)
    publication = payload.model_dump(mode="json", exclude={"revision"})
    if row.status == "PUBLISHED" and row.data.get("publication") == publication:
        return render(db, row)
    require(row.revision == payload.revision, "Contract changed. Refresh before publishing.", 409)
    require(row.status in {"DRAFT", "PAUSED"}, "This contract cannot be published", 409)
    require(
        row.status != "PAUSED" or row.data.get("publication") == publication,
        "Resume with the original cargo weight and timing. Create a new contract for different terms.",
        409,
    )
    require(date.fromisoformat(row.data["endsOn"]) >= now().date(), "This contract has ended", 400)
    require(
        (date.fromisoformat(row.data["endsOn"]) - date.fromisoformat(row.data["startsOn"])).days
        <= 3660,
        "Contract must not exceed ten years",
        400,
    )
    require(
        row.data["requiredVehicles"] <= 200, "A published contract supports up to 200 trucks", 400
    )
    require(
        row.data["loadsPerWeek"] <= row.data["requiredVehicles"] * len(row.data["weekdays"]),
        "Weekly loads exceed one departure per truck per service day. Add service days or split the programme.",
        400,
    )
    row.status = "PUBLISHED"
    row.revision += 1
    row.updated_at = now()
    row.data = {
        **row.data,
        "publication": publication,
        "history": [
            *row.data["history"],
            {"event": "PUBLISHED", "revision": row.revision, "at": iso()},
        ],
    }
    db.flush()
    materialize_contract_loads(db, only=row.id)
    audit(
        db,
        party,
        "CONTRACT_PUBLISHED",
        "FREIGHT_CONTRACT",
        row.id,
        "Contract published to the existing freight marketplace",
    )
    return render(db, row)


def pause(db, party, ident, payload):
    lock_domain(db)
    row = scoped(db, party, ident, True)
    require(row.revision == payload.revision, "Contract changed. Refresh before pausing.", 409)
    require(row.status == "PUBLISHED", "Only published contracts can be paused", 409)
    row.status = "PAUSED"
    row.revision += 1
    row.updated_at = now()
    row.data = {
        **row.data,
        "history": [
            *row.data["history"],
            {"event": "PAUSED", "revision": row.revision, "reason": payload.reason, "at": iso()},
        ],
    }
    audit(db, party, "CONTRACT_PAUSED", "FREIGHT_CONTRACT", row.id, payload.reason)
    db.flush()
    return render(db, row)


def materialize_contract_loads(db, only=None):
    """Idempotent rolling seven-day schedule, under the shared domain lock."""
    from datetime import date, datetime, time, timedelta
    from decimal import Decimal
    from zoneinfo import ZoneInfo

    from app.db.models import Party
    from app.services.domain import refresh_suggestions, sanitize_load
    from app.services.records import get, put

    lock_domain(db)
    current = now()
    zone = ZoneInfo("Africa/Johannesburg")
    today = current.astimezone(zone).date()
    query = select(FreightContract).where(FreightContract.status == "PUBLISHED")
    if only:
        query = query.where(FreightContract.id == only)
    created = 0
    for contract in db.scalars(query):
        owner = db.get(Party, contract.created_by)
        org = db.get(Organisation, contract.organisation_id)
        membership = db.scalar(
            select(OrganisationMembership.id).where(
                OrganisationMembership.user_id == contract.created_by,
                OrganisationMembership.organisation_id == contract.organisation_id,
                OrganisationMembership.status == "ACTIVE",
            )
        )
        if (
            not owner
            or owner.data.get("verification") != "VERIFIED"
            or owner.data.get("suspended")
            or not membership
            or not org
        ):
            continue
        from app.services.rbac import permission_codes

        if owner.data.get("role") != "FREIGHT_OWNER" or "loads.manage" not in permission_codes(
            db, owner, contract.organisation_id
        ):
            continue
        data = contract.data
        config = data["publication"]
        days = sorted(data["weekdays"])
        base, extra = divmod(data["loadsPerWeek"], len(days))
        quantities = {day: base + (index < extra) for index, day in enumerate(days)}
        day = max(today, date.fromisoformat(data["startsOn"]))
        last = min(today + timedelta(days=6), date.fromisoformat(data["endsOn"]))
        occurrences = dict(data.get("occurrences", {}))
        original_org = db.info.get("active_organisation_id")
        try:
            db.info["active_organisation_id"] = contract.organisation_id
            while day <= last:
                key = day.isoformat()
                pickup = datetime.combine(day, time.fromisoformat(data["pickupTime"]), zone)
                count = quantities.get(day.weekday(), 0)
                if count and pickup >= current and key not in occurrences:
                    ident = "LD-CT-" + hashlib.sha256((contract.id + key).encode()).hexdigest()[:32]
                    if not get(db, "loads", ident):
                        rate = Decimal(data["rateAmount"])
                        if data["rateBasis"] == "PER_TON":
                            rate *= Decimal(str(config["weightKg"])) / 1000
                        rate = rate.quantize(Decimal("0.01"))
                        load = {
                            "id": ident,
                            "reference": ident,
                            "ownerId": owner.id,
                            "cargoType": data["cargoType"],
                            "weightKg": config["weightKg"],
                            "trucksRequired": count,
                            "pricingMode": "CUSTOM",
                            "rateBasis": "PER_TRUCK",
                            "offeredRate": {
                                "amount": float(rate),
                                "currency": "ZAR",
                                "vat": data["vat"],
                            },
                            "origin": data["origin"],
                            "destination": data["destination"],
                            "pickupWindow": {
                                "from": pickup.isoformat(),
                                "to": (
                                    pickup + timedelta(hours=config["pickupWindowHours"])
                                ).isoformat(),
                            },
                            "deliveryBy": (
                                pickup + timedelta(hours=config["deliveryHours"])
                            ).isoformat(),
                            "status": "POSTED",
                            "specialRequirements": f"Contract {contract.id}: {data['title']}. {data.get('driversPerTruck', 1)} drivers per truck required. Payment terms: {data['paymentTerms']}. {data.get('instructions', '')}",
                            "stops": [],
                        }
                        load = sanitize_load(db, owner, load)
                        load["contractId"] = contract.id
                        load["contractTitle"] = data["title"]
                        load["requiredBodyTypes"] = data["bodyTypes"]
                        record = put(db, "loads", load, owner.id)
                        record.organisation_id = contract.organisation_id
                        created += 1
                    occurrences[key] = ident
                day += timedelta(days=1)
        finally:
            if original_org is None:
                db.info.pop("active_organisation_id", None)
            else:
                db.info["active_organisation_id"] = original_org
        if occurrences != data.get("occurrences", {}):
            contract.data = {**data, "occurrences": occurrences}
    db.flush()
    if created:
        refresh_suggestions(db)
    return created


def operations(db, party, ident):
    from datetime import date, timedelta

    from app.services.records import get, rows

    contract = scoped(db, party, ident)
    trips = [record.data for record in rows(db, "trips")]
    jobs, weeks = [], {}
    for service_date, load_id in sorted(contract.data.get("occurrences", {}).items()):
        load = get(db, "loads", load_id)
        if not load:
            continue
        data = load.data
        allocated = [trip for trip in trips if trip.get("loadId") == load_id]
        completed = sum(trip.get("status") in {"DELIVERED", "COMPLETED"} for trip in allocated)
        required = data.get("trucksRequired", 1)
        day = date.fromisoformat(service_date)
        monday = (day - timedelta(days=day.weekday())).isoformat()
        week = weeks.setdefault(
            monday,
            {"week": monday, "target": contract.data["loadsPerWeek"], "posted": 0, "completed": 0},
        )
        week["posted"] += required
        week["completed"] += completed
        jobs.append(
            {
                "id": load_id,
                "serviceDate": service_date,
                "status": data["status"],
                "trucksRequired": required,
                "completed": completed,
                "pickupAt": data["pickupWindow"]["from"],
            }
        )
    return {"jobs": jobs, "weeks": list(weeks.values()), "status": contract.status}
