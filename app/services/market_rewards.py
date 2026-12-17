"""Derive points from verified Market payment records."""
from pydantic import Field, model_validator
from sqlalchemy import func, select

from app.core.errors import require
from app.db.models import MarketCustomer, MarketRequest, PlatformSetting
from app.schemas.auth import Input

KEY = "market_rewards"


class Rules(Input):
    movePoints: int = Field(default=50, ge=0, le=10000)
    referralPoints: int = Field(default=150, ge=0, le=10000)
    silver: int = Field(default=500, ge=1, le=1000000)
    gold: int = Field(default=1500, ge=1, le=1000000)
    platinum: int = Field(default=5000, ge=1, le=1000000)

    @model_validator(mode="after")
    def ordered_tiers(self):
        if not self.silver < self.gold < self.platinum:
            raise ValueError("Tier thresholds must increase from Silver to Platinum")
        return self


async def rules(db):
    setting = await db.get(PlatformSetting, KEY)
    return Rules.model_validate(setting.value if setting else {})


async def attach_referral(db, customer, code):
    if not code or "referredBy" in customer.preferences:
        return
    previous = await db.scalar(select(MarketRequest.id).where(
        func.lower(MarketRequest.email) == customer.email
    ).limit(1))
    if previous:
        return
    sponsor = await db.scalar(select(MarketCustomer).where(
        MarketCustomer.preferences["referralCode"].as_string() == code.upper()
    ))
    require(sponsor and sponsor.email != customer.email, "Invalid referral code", 400)
    customer.preferences = {**customer.preferences, "referredBy": sponsor.email}


def payment(row):
    booking = row.data.get("booking") or {}
    invoice = booking.get("invoice") or {}
    return invoice if booking.get("stage") == "DELIVERED" and invoice.get("paidAt") else None


async def summary(db, customer, bookings):
    settings = await rules(db)
    activity = []
    for row in bookings:
        invoice = payment(row)
        if invoice and not invoice.get("refunded"):
            activity.append(dict(kind="Completed move", at=invoice["paidAt"], points=settings.movePoints))

    referrals = await db.scalars(select(MarketRequest).join(
        MarketCustomer, func.lower(MarketRequest.email) == MarketCustomer.email
    ).where(MarketCustomer.preferences["referredBy"].as_string() == customer.email))
    first = {}
    for row in referrals:
        invoice = payment(row)
        if not invoice:
            continue
        previous = first.get(row.email.lower())
        if not previous or (invoice["paidAt"], row.id) < previous[0]:
            first[row.email.lower()] = ((invoice["paidAt"], row.id), invoice)
    for _, invoice in first.values():
        if not invoice.get("refunded"):
            activity.append(dict(kind="Referral", at=invoice["paidAt"], points=settings.referralPoints))

    balance = sum(item["points"] for item in activity)
    levels = [("Bronze", 0), ("Silver", settings.silver), ("Gold", settings.gold), ("Platinum", settings.platinum)]
    tier = next(name for name, threshold in reversed(levels) if balance >= threshold)
    upcoming = next((dict(name=name, points=threshold) for name, threshold in levels if balance < threshold), None)
    return dict(balance=balance, tier=tier, next=upcoming,
                code=customer.preferences.get("referralCode"),
                activity=sorted(activity, key=lambda item: item["at"], reverse=True))
