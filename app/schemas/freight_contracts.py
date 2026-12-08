"""Private freight contract terms; lifecycle and ownership are server controlled."""

from datetime import date
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import Field, field_validator, model_validator

from app.schemas.auth import Input
from app.schemas.domain import Body, Cargo, Place
from app.services.matching import BODIES


class ContractTerms(Input):
    title: str = Field(min_length=3, max_length=160)
    origin: Place
    destination: Place
    cargoType: Cargo
    bodyTypes: list[Body] = Field(min_length=1, max_length=13)
    requiredVehicles: int = Field(ge=1, le=10000, strict=True)
    driversPerTruck: int = Field(default=1, ge=1, le=100, strict=True)
    loadsPerWeek: int = Field(ge=1, le=100000, strict=True)
    startsOn: date
    endsOn: date
    weekdays: list[Annotated[int, Field(strict=True, ge=0, le=6)]] = Field(
        min_length=1, max_length=7
    )
    pickupTime: str = Field(pattern=r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    rateAmount: Decimal = Field(gt=0, le=100000000, max_digits=11, decimal_places=2)
    rateBasis: Literal["PER_LOAD", "PER_TON"]
    vat: Literal["incl", "excl"]
    paymentTerms: str = Field(min_length=3, max_length=1000)
    instructions: str = Field(default="", max_length=3000)

    @field_validator("startsOn", "endsOn", mode="before")
    @classmethod
    def iso_date(cls, value):
        import re

        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            raise ValueError("Use a valid date in YYYY-MM-DD format")
        return value

    @field_validator("title", "paymentTerms", "instructions", mode="before")
    @classmethod
    def trim(cls, value):
        return value.strip() if isinstance(value, str) else value

    @model_validator(mode="after")
    def valid_terms(self):
        if self.endsOn < self.startsOn:
            raise ValueError("Contract end date must follow its start date")
        if any(type(day) is not int or day < 0 or day > 6 for day in self.weekdays) or len(
            set(self.weekdays)
        ) != len(self.weekdays):
            raise ValueError("Choose distinct service weekdays from Monday to Sunday")
        if len(set(self.bodyTypes)) != len(self.bodyTypes) or any(
            body not in BODIES[self.cargoType] for body in self.bodyTypes
        ):
            raise ValueError("Choose compatible vehicle body types for this cargo")
        return self


class ContractCreate(ContractTerms):
    requestId: UUID


class ContractUpdate(ContractTerms):
    revision: int = Field(ge=1, strict=True)


class ContractArchive(Input):
    revision: int = Field(ge=1, strict=True)
    reason: str = Field(min_length=3, max_length=1000)

    @field_validator("reason", mode="before")
    @classmethod
    def trim(cls, value):
        return value.strip() if isinstance(value, str) else value


class ContractMatching(Input):
    weightKg: float = Field(gt=0, le=1000000, allow_inf_nan=False)
    pickupWindowHours: int = Field(default=6, ge=1, le=24, strict=True)


class ContractPublish(Input):
    revision: int = Field(ge=1, strict=True)
    weightKg: float = Field(gt=0, le=200000, allow_inf_nan=False)
    pickupWindowHours: int = Field(default=6, ge=1, le=24, strict=True)
    deliveryHours: int = Field(default=24, ge=1, le=720, strict=True)

    @model_validator(mode="after")
    def delivery_after_window(self):
        if self.deliveryHours < self.pickupWindowHours:
            raise ValueError("Delivery allowance must cover the pickup window")
        return self
