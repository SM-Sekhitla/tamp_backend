from datetime import datetime

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

Json = JSON().with_variant(JSONB, "postgresql")


class User(Base):
    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(512))
    data: Mapped[dict] = mapped_column(Json)
    onboarding: Mapped[dict] = mapped_column(Json, default=dict)


# Compatibility alias while the API's public `Party` name is migrated separately.
Party = User


class Organisation(Base):
    __tablename__ = "organisations"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    name: Mapped[str] = mapped_column(String(200), index=True)
    type: Mapped[str] = mapped_column(String(40), index=True)
    verification: Mapped[str] = mapped_column(String(20), default="PENDING", index=True)
    data: Mapped[dict] = mapped_column(Json, default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Role(Base):
    __tablename__ = "roles"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    name: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    scope: Mapped[str] = mapped_column(String(20), index=True)
    description: Mapped[str] = mapped_column(String(300), default="")
    system: Mapped[bool] = mapped_column(Boolean, default=True)


class Permission(Base):
    __tablename__ = "permissions"
    code: Mapped[str] = mapped_column(String(100), primary_key=True)
    description: Mapped[str] = mapped_column(String(300))


class RolePermission(Base):
    __tablename__ = "role_permissions"
    role_id: Mapped[str] = mapped_column(
        ForeignKey("roles.id", ondelete="CASCADE"), primary_key=True
    )
    permission_code: Mapped[str] = mapped_column(
        ForeignKey("permissions.code", ondelete="CASCADE"), primary_key=True
    )


class PlatformSetting(Base):
    __tablename__ = "platform_settings"
    key: Mapped[str] = mapped_column(String(100), primary_key=True)
    value: Mapped[dict] = mapped_column(Json, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_by: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )


class OrganisationMembership(Base):
    __tablename__ = "organisation_memberships"
    __table_args__ = (UniqueConstraint("organisation_id", "user_id"),)
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE"), index=True
    )
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[str] = mapped_column(String(20), default="ACTIVE", index=True)
    is_primary: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserRole(Base):
    __tablename__ = "user_roles"
    __table_args__ = (UniqueConstraint("user_id", "role_id", "organisation_id"),)
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    role_id: Mapped[str] = mapped_column(
        ForeignKey("roles.id", ondelete="CASCADE"), index=True
    )
    organisation_id: Mapped[str | None] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    assigned_by: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class UserPermissionOverride(Base):
    __tablename__ = "user_permission_overrides"
    __table_args__ = (
        UniqueConstraint("user_id", "organisation_id", "permission_code"),
    )
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    organisation_id: Mapped[str | None] = mapped_column(
        ForeignKey("organisations.id", ondelete="CASCADE"), nullable=True, index=True
    )
    permission_code: Mapped[str] = mapped_column(
        ForeignKey("permissions.code", ondelete="CASCADE"), index=True
    )
    enabled: Mapped[bool] = mapped_column(Boolean)
    updated_by: Mapped[str | None] = mapped_column(
        ForeignKey("users.id", ondelete="SET NULL"), nullable=True
    )
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class Session(Base):
    __tablename__ = "sessions"
    token: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    active_organisation_id: Mapped[str | None] = mapped_column(
        ForeignKey("organisations.id", ondelete="SET NULL"), nullable=True, index=True
    )
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    ip_address: Mapped[str | None] = mapped_column(String(64), nullable=True)
    user_agent: Mapped[str | None] = mapped_column(String(300), nullable=True)


class EmailCode(Base):
    __tablename__ = "email_codes"
    key: Mapped[str] = mapped_column(String(300), primary_key=True)
    digest: Mapped[str] = mapped_column(String(64))
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    target: Mapped[str] = mapped_column(String(254))


class RateBucket(Base):
    __tablename__ = "rate_buckets"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    count: Mapped[int] = mapped_column(Integer)
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class VehiclePosition(Base):
    __tablename__ = "vehicle_positions"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    trip_id: Mapped[str] = mapped_column(ForeignKey("trips.id", ondelete="CASCADE"), index=True)
    truck_id: Mapped[str] = mapped_column(ForeignKey("trucks.id", ondelete="CASCADE"), index=True)
    reported_by: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    recorded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    lat: Mapped[float] = mapped_column(Float)
    lng: Mapped[float] = mapped_column(Float)
    accuracy_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    speed_kph: Mapped[float | None] = mapped_column(Float, nullable=True)
    heading: Mapped[float | None] = mapped_column(Float, nullable=True)


# Separate domain tables retain relational ownership/references; JSONB stores
# the nested camelCase wire document (places, score breakdowns, proof, etc.).
MODELS = {}
for name in [
    "loads",
    "vehicles",
    "vehicleDriverAssignments",
    "driverDocuments",
    "trucks",
    "matches",
    "route_quotes",
    "match_offers",
    "trips",
    "ratings",
    "disputes",
    "acceptances",
    "reservations",
    "audit",
    "fuelLogs",
    "maintenance",
    "proofs",
    "incidents",
    "invoices",
    "transactions",
    "dispatches",
    "conversations",
    "messages",
    "notifications",
    "uploads",
    "webhooks",
    "deliveries",
    "freightCustomers",
    "savedLocations",
    "loadTemplates",
    "hireAssets",
    "assetBookings",
    "charterBookings",
    "assetMoves",
]:
    attrs = {
        "__tablename__": name,
        "id": mapped_column(String(80), primary_key=True),
        "owner_id": mapped_column(ForeignKey("users.id"), nullable=True, index=True),
        "organisation_id": mapped_column(
            ForeignKey("organisations.id"), nullable=True, index=True
        ),
        "data": mapped_column(Json, nullable=False),
    }
    if name == "charterBookings":
        attrs["organisation_id"] = mapped_column(ForeignKey("organisations.id"), nullable=False, index=True)
    refs = {
        "vehicleDriverAssignments": {"vehicle_id": "vehicles", "driver_id": "users"},
        "driverDocuments": {"driver_id": "users"},
        "trucks": {"vehicle_id": "vehicles"},
        "assetBookings": {"asset_id": "hireAssets", "supplier_id": "organisations"},
        "charterBookings": {"supplier_id": "organisations"},
        "matches": {"load_id": "loads", "truck_id": "trucks"},
        "route_quotes": {"load_id": "loads", "truck_id": "trucks", "match_id": "matches"},
        "match_offers": {"match_id": "matches"},
        "trips": {"match_id": "matches"},
        "ratings": {"trip_id": "trips"},
        "disputes": {"trip_id": "trips"},
        "acceptances": {"match_id": "matches"},
        "reservations": {"load_id": "loads", "truck_id": "trucks"},
        "proofs": {"load_id": "loads", "trip_id": "trips"},
        "incidents": {"load_id": "loads", "trip_id": "trips"},
        "invoices": {"load_id": "loads", "trip_id": "trips", "match_id": "matches"},
        "transactions": {"invoice_id": "invoices"},
        "dispatches": {"trip_id": "trips", "truck_id": "trucks"},
        "conversations": {"trip_id": "trips"},
        "messages": {"conversation_id": "conversations"},
        "fuelLogs": {"truck_id": "trucks"},
        "maintenance": {"truck_id": "trucks"},
    }
    for column, target in refs.get(name, {}).items():
        attrs[column] = mapped_column(ForeignKey(target + ".id"), nullable=False, index=True)
    MODELS[name] = type(name[0].upper() + name[1:], (Base,), attrs)
Index(
    "one_live_match_per_load_truck",
    MODELS["matches"].load_id,
    MODELS["matches"].truck_id,
    unique=True,
    postgresql_where=text("data->>'status' IN ('ACCEPTED', 'CONFIRMED')"),
)
Index(
    "one_offer_revision_per_match",
    MODELS["match_offers"].match_id,
    text("(data->>'revision')"),
    unique=True,
)
Index("one_active_trip_per_truck_match", MODELS["trips"].match_id, unique=True)
Index(
    "one_reservation_per_load_truck",
    MODELS["reservations"].load_id,
    MODELS["reservations"].truck_id,
    unique=True,
    postgresql_where=text("data->>'status' = 'RESERVED'"),
)
Index(
    "one_rating_per_party_trip", MODELS["ratings"].owner_id, MODELS["ratings"].trip_id, unique=True
)


class ReturnLoadReservation(Base):
    __tablename__ = "return_load_reservations"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    truck_id: Mapped[str] = mapped_column(ForeignKey("trucks.id"), index=True)
    load_id: Mapped[str] = mapped_column(ForeignKey("loads.id"), index=True)
    parent_trip_id: Mapped[str] = mapped_column(ForeignKey("trips.id"), index=True)
    supplier_id: Mapped[str] = mapped_column(ForeignKey("organisations.id"), index=True)
    organisation_id: Mapped[str] = mapped_column(ForeignKey("organisations.id"), index=True)
    status: Mapped[str] = mapped_column(String(30), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(Json)


Index("one_pending_return_per_truck", ReturnLoadReservation.truck_id, unique=True,
      postgresql_where=text("status IN ('REQUESTED', 'RESERVED')"),
      sqlite_where=text("status IN ('REQUESTED', 'RESERVED')"))


class SharedLoadAgreement(Base):
    __tablename__ = 'shared_load_agreements'
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    truck_id: Mapped[str] = mapped_column(ForeignKey('trucks.id'), index=True)
    first_load_id: Mapped[str] = mapped_column(ForeignKey('loads.id'), index=True)
    second_load_id: Mapped[str] = mapped_column(ForeignKey('loads.id'), index=True)
    supplier_id: Mapped[str] = mapped_column(ForeignKey('organisations.id'), index=True)
    first_owner_id: Mapped[str] = mapped_column(ForeignKey('organisations.id'), index=True)
    second_owner_id: Mapped[str] = mapped_column(ForeignKey('organisations.id'), index=True)
    status: Mapped[str] = mapped_column(String(30), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(Json)


class SharedJourney(Base):
    __tablename__ = 'shared_journeys'
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    agreement_id: Mapped[str] = mapped_column(ForeignKey('shared_load_agreements.id'), unique=True)
    supplier_id: Mapped[str] = mapped_column(ForeignKey('organisations.id'), index=True)
    driver_id: Mapped[str | None] = mapped_column(ForeignKey('users.id'), nullable=True, index=True)
    status: Mapped[str] = mapped_column(String(30), index=True)
    data: Mapped[dict] = mapped_column(Json)


class SharedInvoice(Base):
    __tablename__ = 'shared_invoices'
    __table_args__ = (UniqueConstraint('journey_id', 'load_id', name='one_shared_invoice_per_shipment'),)
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    journey_id: Mapped[str] = mapped_column(ForeignKey('shared_journeys.id'), index=True)
    load_id: Mapped[str] = mapped_column(ForeignKey('loads.id'), index=True)
    customer_id: Mapped[str] = mapped_column(ForeignKey('organisations.id'), index=True)
    supplier_id: Mapped[str] = mapped_column(ForeignKey('organisations.id'), index=True)
    status: Mapped[str] = mapped_column(String(30), index=True)
    data: Mapped[dict] = mapped_column(Json)


class FreightContract(Base):
    __tablename__ = 'freight_contracts'
    __table_args__ = (UniqueConstraint('organisation_id', 'request_id', name='one_contract_request_per_org'),)
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    organisation_id: Mapped[str] = mapped_column(ForeignKey('organisations.id'), index=True)
    created_by: Mapped[str] = mapped_column(ForeignKey('users.id'))
    request_id: Mapped[str] = mapped_column(String(36))
    status: Mapped[str] = mapped_column(String(30), index=True)
    revision: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    data: Mapped[dict] = mapped_column(Json)


class MarketRequest(Base):
    __tablename__ = "market_requests"
    id: Mapped[str] = mapped_column(String(80), primary_key=True)
    email: Mapped[str] = mapped_column(String(254))
    expires: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    data: Mapped[dict] = mapped_column(Json)
    photos: Mapped[list] = mapped_column(Json, deferred=True)


class MarketCustomer(Base):
    __tablename__ = "market_customers"
    email: Mapped[str] = mapped_column(String(254), primary_key=True)
    password_hash: Mapped[str | None] = mapped_column(String(512))
    session_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    expires: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    failures: Mapped[int] = mapped_column(Integer, default=0)
    retry_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    preferences: Mapped[dict] = mapped_column(Json, default=dict)
