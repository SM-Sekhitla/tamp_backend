"""Public, read-only local transport discovery. No reservation or identity required."""

from datetime import datetime, timedelta
from math import ceil
from typing import Literal

from fastapi import APIRouter, Request, Depends, Response
from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.errors import require
from app.core.security import now, token_hash
from app.db.models import MODELS, MarketRequest, User
from app.db.session import get_session
from app.schemas.auth import Input
from app.schemas.domain import Coordinates, RouteInput
from app.services import maps, market_matching
from app.services.market_booking import CLOSED
from app.services.matching import distance, dt

router = APIRouter()


class MarketSearch(Input):
    origin: Coordinates
    destination: Coordinates
    category: Literal["ANY", "BAKKIE", "PANEL_VAN", "MINI_TRUCK", "MEDIUM_TRUCK"]
    pickup: datetime | None = None
    weightKg: float | None = Field(default=None, gt=0, le=200000)
    volumeM3: float | None = Field(default=None, gt=0, le=10000)
    assistance: bool = False
    covered: bool = False

    @model_validator(mode="after")
    def validate_route(self):
        if self.pickup and self.pickup.tzinfo is None:
            raise ValueError("Use a timezone-aware pickup")
        if self.origin == self.destination:
            raise ValueError("Choose different pickup and delivery points")
        return self


def options(db, search, start, end, route_km, requested_at, private=False):
    rules = market_matching.rules_for(db)
    truck, vehicle = MODELS["trucks"], MODELS["vehicles"]
    inventory = (
        select(truck.data, vehicle.data, User.data)
        .join_from(truck, vehicle, truck.vehicle_id == vehicle.id)
        .join_from(truck, User, truck.owner_id == User.id)
        .where(
            truck.data["market"]["mode"].as_string().in_(["BOTH", "MARKET"]),
            truck.data["status"].as_string() == "AVAILABLE",
            ~select(MarketRequest.id)
            .where(
                MarketRequest.data["booking"]["driver"].as_string() == truck.owner_id,
                MarketRequest.data["booking"]["stage"].as_string().not_in(CLOSED),
            )
            .exists(),
            vehicle.data["verification"].as_string() == "VERIFIED",
            vehicle.data["status"].as_string() == "ACTIVE",
            User.data["verification"].as_string() == "VERIFIED",
        )
    )
    results = []
    groups = {}
    for posting, asset, operator in db.execute(inventory):
        settings = posting["market"]
        if not market_matching.individual_driver(operator) or not market_matching.local_vehicle(
            posting
        ):
            continue
        if operator.get("suspended") or asset.get("category") == "PASSENGER":
            continue
        if search.category not in ("ANY", settings["category"]):
            continue
        if not settings["scheduled" if search.pickup else "immediate"]:
            continue
        if search.assistance and not settings["loadingAssistance"]:
            continue
        if search.covered and not settings["covered"]:
            continue
        if posting["payloadCapacityKg"] < (search.weightKg or 0):
            continue
        volume = posting.get("volumeCapacityM3")
        if search.volumeM3 and (not volume or volume < search.volumeM3):
            continue
        km = distance(search.origin.model_dump(), posting["currentLocation"])
        if km > min(settings["serviceRadiusKm"], rules.maxPickupRadiusKm):
            continue
        band = max(5, ceil(km / 5) * 5)
        travel = timedelta(minutes=ceil(band * 60 / 40))
        available = dt(posting["availableFrom"])
        if search.pickup:
            slack = (start - max(available, requested_at) - travel).total_seconds() / 60
            if slack < 0:
                continue
            finish = end
        else:
            if available > start:
                continue
            finish = end + travel
            slack = max(0, 60 - travel.total_seconds() / 60)
        if dt(posting["availableTo"]) < finish:
            continue
        if not posting.get("licenceNumber") or len(posting.get("documents", [])) < 3:
            continue
        if (posting.get("licenceExpiry") or "")[:10] < (
            finish.astimezone(requested_at.tzinfo) + timedelta(hours=2)
        ).date().isoformat():
            continue
        if any(
            r.get("reviewStatus") == "REJECTED" for r in posting.get("documentReviews", {}).values()
        ):
            continue
        estimate = max(settings["minimumCharge"], route_km * settings["ratePerKm"])
        if estimate < 0.005:
            continue
        # Explicit public fields only. Never send exact locations or raw fleet records.
        results.append(
            {
                "slack": slack,
                "providerGroup": groups.setdefault(operator["id"], len(groups)),
                "listing": token_hash(
                    "market:" + posting["id"] + ":" + operator["id"] + ":" + str(round(estimate, 2))
                ),
                **(
                    {
                        "owner": operator["id"],
                        "truck": posting["id"],
                        "registration": posting.get("registration"),
                    }
                    if private
                    else {}
                ),
                "estimateZar": round(estimate, 2),
                "rating": operator.get("ratingAvg"),
                "category": settings["category"],
                "provider": f"Individual driver {groups[operator['id']] + 1}",
                "payloadKg": posting["payloadCapacityKg"],
                "volumeM3": volume,
                "pickupBandKm": band,
                "covered": settings["covered"],
                "assistance": settings["loadingAssistance"],
                "helpers": settings["helpers"],
            }
        )
    return market_matching.rank(results, rules, search)


@router.post("/api/v1/market/search", tags=["market"])
async def search_market(
    data: MarketSearch, response: Response, request: Request, db: AsyncSession = Depends(get_session)
):
    response.headers["Cache-Control"] = "no-store"
    start = requested_at = now()
    if data.pickup:
        require(data.pickup > start, "Choose a future pickup time", 400)
        start = data.pickup
    route = await maps.route(RouteInput(origin=data.origin, destination=data.destination))
    end = start + timedelta(minutes=route["durationMin"])
    from app.api.v1.market_quotes import COOKIE, session_customer
    from app.core.errors import AppError

    favourites = {}
    if request.cookies.get(COOKIE):
        try:
            customer = await session_customer(db, request)
            favourites = customer.preferences.get("drivers", {})
        except AppError as error:
            if error.status != 401:
                raise
    vehicles = await db.run_sync(options, data, start, end, route["distanceKm"], requested_at,
                                 private=bool(favourites))
    for vehicle in vehicles:
        owner = vehicle.pop("owner", None)
        vehicle.pop("truck", None)
        vehicle.pop("registration", None)
        favourite = favourites.get(token_hash("market-favourite:" + str(owner)))
        if favourite:
            vehicle.update(favourite=True, provider=favourite["name"])
    vehicles.sort(key=lambda vehicle: not vehicle.get("favourite", False))
    return {
        "distanceKm": route["distanceKm"],
        "durationMin": route["durationMin"],
        "estimated": route["provider"] == "estimated",
        "vehicles": vehicles,
    }
