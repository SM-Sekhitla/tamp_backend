"""Rank eligible local vehicles without exposing fleet coordinates."""

from typing import Annotated

from pydantic import Field, model_validator

from app.db.models import PlatformSetting
from app.schemas.auth import Input

KEY = "market_matching"
Points = Annotated[int, Field(strict=True, ge=0, le=100)]


class Weights(Input):
    proximity: Points
    suitability: Points
    timing: Points
    price: Points
    rating: Points

    @model_validator(mode="after")
    def total(self):
        if sum(self.model_dump().values()) != 100:
            raise ValueError("Market weights must total 100")
        return self


class MarketRules(Input):
    weights: Weights
    maxPickupRadiusKm: int = Field(strict=True, ge=1, le=500)
    minimumScore: Points


DEFAULT = MarketRules(
    weights=Weights(proximity=30, suitability=25, timing=20, price=15, rating=10),
    maxPickupRadiusKm=500,
    minimumScore=0,
)


def rules_for(db):
    record = db.get(PlatformSetting, KEY)
    return MarketRules.model_validate(record.value) if record else DEFAULT


def rank(results, rules, search):
    if not results:
        return []
    cheapest = min(item["estimateZar"] for item in results)
    ranked = []
    for item in results:
        utilisation = []
        if search.weightKg:
            utilisation.append(search.weightKg / item["payloadKg"])
        if search.volumeM3:
            utilisation.append(search.volumeM3 / item["volumeM3"])
        rating = item["rating"]
        factors = {
            "proximity": max(0, 1 - (item["pickupBandKm"] - 5) / rules.maxPickupRadiusKm),
            "suitability": max(utilisation, default=0.5),
            "timing": min(1, item.pop("slack") / 60),
            "price": cheapest / item["estimateZar"],
            "rating": 0.5 if rating is None else rating / 5,
        }
        parts = {
            key: round(weight * factors[key], 1)
            for key, weight in rules.weights.model_dump().items()
        }
        score = round(sum(parts.values()), 1)
        if score >= rules.minimumScore:
            ranked.append(dict(item, score=score, breakdown=parts))
    ranked.sort(key=lambda v: (-v["score"], v["pickupBandKm"], v["estimateZar"], v["provider"]))
    return ranked[:20]


def individual_driver(data):
    kind = data.get("transporterType")
    return data.get("role") == "TRANSPORTER" and (
        kind == "Individual" or (not kind and data.get("ownerOperator") is True)
    )


def local_vehicle(posting):
    market = posting.get("market") or {}
    category = market.get("category")
    body = posting.get("bodyType")
    return (
        market.get("selfDrive") is True
        and posting.get("driverId") in (None, posting.get("transporterId"))
        and 0 < posting.get("payloadCapacityKg", 0) <= 8000
        and (
            (category in ("BAKKIE", "PANEL_VAN", "MINI_TRUCK") and category == body)
            or (category == "MEDIUM_TRUCK" and body not in ("BAKKIE", "PANEL_VAN", "MINI_TRUCK"))
        )
    )
