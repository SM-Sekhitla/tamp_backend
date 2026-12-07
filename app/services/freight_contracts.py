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
