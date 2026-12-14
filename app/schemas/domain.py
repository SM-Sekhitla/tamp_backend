from datetime import datetime
from typing import Literal

from pydantic import Field, model_validator

from app.schemas.auth import Input

Cargo = Literal[
    "GENERAL_PALLETISED",
    "BULK_DRY",
    "BULK_LIQUID",
    "REFRIGERATED",
    "ABNORMAL",
    "CONTAINERISED",
    "LIVESTOCK",
    "VEHICLES",
    "HAZARDOUS",
]
Body = Literal[
    "TAUTLINER", "FLATBED", "TIPPER", "TANKER", "REFRIGERATED", "SIDE_TIPPER", "LOWBED", "DROPSIDE",
    "CONTAINER_SKELETAL", "BOX_TRUCK", "CRANE_TRUCK",
    "CAR_CARRIER", "LIVESTOCK_CARRIER",
]


class Coordinates(Input):
    lat: float = Field(ge=-90, le=90, allow_inf_nan=False)
    lng: float = Field(ge=-180, le=180, allow_inf_nan=False)


class Place(Coordinates):
    label: str = Field(min_length=1, max_length=300)
    province: str = Field(max_length=30)


class Window(Input):
    from_: datetime = Field(alias="from")
    to: datetime

    @model_validator(mode="after")
    def order(self):
        if self.from_.tzinfo is None or self.to.tzinfo is None or self.from_ > self.to:
            raise ValueError("Use ordered, timezone-aware dates")
        return self


class Money(Input):
    amount: float = Field(ge=0, allow_inf_nan=False)
    currency: Literal["ZAR"]
    vat: Literal["incl", "excl"]


class FreightCustomerUpsert(Input):
    id: str | None = Field(default=None, max_length=80)
    name: str = Field(min_length=2, max_length=200)
    accountCode: str | None = Field(default=None, max_length=80)
    contactName: str | None = Field(default=None, max_length=200)
    contactEmail: str | None = Field(default=None, max_length=254)
    contactPhone: str | None = Field(default=None, max_length=50)
    billingEmail: str | None = Field(default=None, max_length=254)
    notes: str | None = Field(default=None, max_length=2000)
    active: bool = True


class SavedLocationUpsert(Input):
    id: str | None = Field(default=None, max_length=80)
    customerId: str | None = Field(default=None, max_length=80)
    name: str = Field(min_length=2, max_length=200)
    place: Place
    contactName: str | None = Field(default=None, max_length=200)
    contactPhone: str | None = Field(default=None, max_length=50)
    instructions: str | None = Field(default=None, max_length=2000)
    active: bool = True


class LoadTemplateUpsert(Input):
    id: str | None = Field(default=None, max_length=80)
    name: str = Field(min_length=2, max_length=200)
    customerId: str | None = Field(default=None, max_length=80)
    originLocationId: str | None = Field(default=None, max_length=80)
    destinationLocationId: str | None = Field(default=None, max_length=80)
    cargoType: Cargo
    weightKg: float = Field(gt=0, le=200000, allow_inf_nan=False)
    volumeM3: float | None = Field(default=None, gt=0, le=10000)
    specialRequirements: str | None = Field(default=None, max_length=4000)
    active: bool = True


class FreightWorkspaceDelete(Input):
    kind: Literal["CUSTOMER", "LOCATION", "TEMPLATE"]
    id: str = Field(min_length=1, max_length=80)


class LoadStop(Input):
    id: str = Field(min_length=1, max_length=80)
    sequence: int = Field(ge=0, le=99)
    kind: Literal["PICKUP", "DROPOFF"]
    place: Place
    window: Window
    contactName: str | None = Field(default=None, max_length=200)
    contactPhone: str | None = Field(default=None, max_length=50)
    instructions: str | None = Field(default=None, max_length=2000)
    cargoWeightKg: float | None = Field(default=None, gt=0, le=200000)
    status: Literal["PENDING", "ARRIVED", "COMPLETED", "FAILED", "SKIPPED"] = "PENDING"
    arrivedAt: datetime | None = None
    completedAt: datetime | None = None
    proofId: str | None = Field(default=None, max_length=80)


class LoadRecurrence(Input):
    scheduleId: str = Field(min_length=1, max_length=80)
    frequency: Literal["WEEKLY", "SPECIFIC_DAYS"]
    daysOfWeek: list[int] = Field(min_length=1, max_length=7)
    nextPostAt: datetime
    endsOn: datetime | None = None
    active: bool = True
    isTemplate: bool = True
    occurrenceDate: datetime | None = None

    @model_validator(mode="after")
    def valid_schedule(self):
        if len(set(self.daysOfWeek)) != len(self.daysOfWeek) or any(day < 0 or day > 6 for day in self.daysOfWeek):
            raise ValueError("Recurring days must be unique values from Monday to Sunday")
        if self.nextPostAt.tzinfo is None or (self.endsOn and self.endsOn.tzinfo is None):
            raise ValueError("Recurring dates must include a timezone")
        return self


class LoadInput(Input):
    transportMode: Literal["DEDICATED", "SHARED"] = "DEDICATED"
    sharingRestrictions: str = Field(default="", max_length=2000)
    ownerId: str
    customerId: str | None = Field(default=None, max_length=80)
    templateId: str | None = Field(default=None, max_length=80)
    cargoType: Cargo
    weightKg: float = Field(gt=0, le=200000, allow_inf_nan=False)
    volumeM3: float | None = Field(default=None, gt=0, le=10000)
    trucksRequired: int = Field(default=1, ge=1, le=200)
    pricingMode: Literal["PLATFORM", "CUSTOM"] = "PLATFORM"
    rateBasis: Literal["PER_TRIP", "PER_TRUCK", "PER_TONNE", "PER_KM"] = "PER_TRIP"
    offeredRate: Money | None = None
    origin: Place
    destination: Place
    distanceKm: float = Field(ge=0, le=30000, allow_inf_nan=False)
    pickupWindow: Window
    deliveryBy: datetime
    specialRequirements: str | None = Field(default=None, max_length=4000)
    stops: list[LoadStop] = Field(default_factory=list, max_length=20)
    recurrence: LoadRecurrence | None = None

    @model_validator(mode="after")
    def dates(self):
        if self.transportMode == "SHARED" and (self.cargoType != "GENERAL_PALLETISED" or self.trucksRequired != 1 or self.volumeM3 is None or self.volumeM3 <= 0):
            raise ValueError("Shared transport requires general palletised cargo, one truck and a positive cargo volume")
        if self.pricingMode == "CUSTOM" and (
            self.offeredRate is None or self.offeredRate.amount <= 0
        ):
            raise ValueError("Enter a positive offered rate when using custom pricing")
        if self.pricingMode == "PLATFORM" and self.offeredRate is not None:
            raise ValueError("A custom offered rate is only valid with custom pricing")
        if self.deliveryBy.tzinfo is None or self.deliveryBy < self.pickupWindow.from_:
            raise ValueError("Delivery must follow pickup and include a timezone")
        if self.stops:
            if len(self.stops) < 2 or self.stops[0].kind != "PICKUP" or self.stops[-1].kind != "DROPOFF":
                raise ValueError("A route must start with a pickup and end with a drop-off")
            if [stop.sequence for stop in self.stops] != list(range(len(self.stops))):
                raise ValueError("Stop sequence must be contiguous and start at zero")
            if any(self.stops[index].window.from_ > self.stops[index + 1].window.to for index in range(len(self.stops) - 1)):
                raise ValueError("Stop windows must follow the route order")
        return self


class TransportDimensions(Input):
    lengthM: float = Field(gt=0, le=100)
    widthM: float = Field(gt=0, le=30)
    heightM: float = Field(gt=0, le=30)


class Load(LoadInput):
    contractId: str | None = Field(default=None, max_length=80)
    contractTitle: str | None = Field(default=None, max_length=200)
    assetMoveId: str | None = Field(default=None, max_length=80)
    transportDimensions: TransportDimensions | None = None
    id: str = Field(min_length=1, max_length=80)
    reference: str
    status: Literal[
        "DRAFT", "POSTED", "MATCHED", "CONFIRMED", "COMPLETED", "CLOSED", "CANCELLED", "EXPIRED"
    ]
    createdAt: datetime
    requiredBodyTypes: list[Body]
    platformQuote: Money | None = None
    targetRate: Money | None = None


class Lane(Input):
    origin: str
    destination: str
    originPlace: Place | None = None
    destinationPlace: Place | None = None


class StoredDocument(Input):
    id: str | None = Field(default=None, max_length=100)
    name: str = Field(min_length=1, max_length=200)
    url: str = Field(min_length=1, max_length=300)
    contentType: str | None = Field(default=None, max_length=150)
    size: int | None = Field(default=None, ge=1)
    category: str | None = Field(default=None, max_length=80)
    status: str | None = Field(default=None, max_length=40)
    uploadedAt: str | None = Field(default=None, max_length=80)
    uploadedBy: str | None = Field(default=None, max_length=100)
    expiresAt: str | None = Field(default=None, max_length=80)
    reviewStatus: str | None = Field(default=None, max_length=40)
    reviewReason: str | None = Field(default=None, max_length=2000)
    reviewedAt: str | None = Field(default=None, max_length=80)
    reviewedBy: str | None = Field(default=None, max_length=100)


class DocumentReview(Input):
    reviewStatus: Literal["PENDING", "APPROVED", "REJECTED"] = "PENDING"
    reviewReason: str | None = Field(default=None, max_length=2000)
    reviewedAt: str | None = Field(default=None, max_length=80)
    reviewedBy: str | None = Field(default=None, max_length=100)


LocalBody = Literal["BAKKIE", "PANEL_VAN", "MINI_TRUCK"]


class MarketSettings(Input):
    mode: Literal["OFF", "MARKET", "BOTH"]
    serviceRadiusKm: int = Field(ge=1, le=500)
    minimumCharge: float = Field(ge=0, le=1000000)
    ratePerKm: float = Field(ge=0, le=1000000)
    helpers: int = Field(ge=0, le=20)
    loadingAssistance: bool
    covered: bool
    immediate: bool
    scheduled: bool
    selfDrive: bool
    category: Literal["BAKKIE", "PANEL_VAN", "MINI_TRUCK", "MEDIUM_TRUCK", "HEAVY_TRUCK"]

    @model_validator(mode="after")
    def check_market(self):
        if self.mode != "OFF":
            if not (self.immediate or self.scheduled):
                raise ValueError("Choose immediate or scheduled work")
            if not (self.minimumCharge or self.ratePerKm):
                raise ValueError("Set a minimum charge or kilometre rate")
        if self.helpers and not self.loadingAssistance:
            raise ValueError("Helpers require loading assistance")
        return self


class Truck(Input):
    market: MarketSettings | None = None
    allowLoadSharing: bool = False
    id: str = Field(min_length=1, max_length=80)
    transporterId: str
    driverId: str | None = None
    vehicleId: str | None = Field(default=None, max_length=80)
    registration: str = Field(min_length=1, max_length=40)
    bodyType: Body | LocalBody
    payloadCapacityKg: float = Field(gt=0, le=200000, allow_inf_nan=False)
    volumeCapacityM3: float | None = Field(default=None, gt=0)
    transportDimensions: TransportDimensions | None = None
    currentLocation: Place
    availableFrom: datetime
    availableTo: datetime
    preferredLanes: list[Lane] = Field(default_factory=list, max_length=50)
    status: Literal["AVAILABLE", "RESERVED", "ON_TRIP", "OFFLINE", "EXPIRED"]
    createdAt: datetime
    licenceNumber: str | None = Field(default=None, min_length=1, max_length=80)
    licenceExpiry: str | None = None
    alwaysAvailable: bool = False
    vin: str | None = Field(default=None, min_length=17, max_length=17, pattern=r"^[A-HJ-NPR-Z0-9]{17}$")
    make: str | None = Field(default=None, max_length=80)
    model: str | None = Field(default=None, max_length=80)
    year: int | None = Field(default=None, ge=1950, le=2100)
    photos: list[str] = Field(default_factory=list, max_length=20)
    documents: list[str] = Field(default_factory=list, max_length=20)
    documentMetadata: list[StoredDocument] = Field(default_factory=list, max_length=20)
    # Stored with the truck so platform document decisions survive edits. The
    # sync service preserves the database value; clients cannot alter reviews.
    documentReviews: dict[str, DocumentReview] = Field(default_factory=dict, max_length=20)
    vehicleVerification: Literal["UNVERIFIED", "PENDING", "VERIFIED", "REJECTED"] | None = None
    vehicleVerificationUpdatedAt: str | None = Field(default=None, max_length=80)

    @model_validator(mode="after")
    def dates(self):
        if self.bodyType in ("BAKKIE", "PANEL_VAN", "MINI_TRUCK"):
            if not self.market or self.market.category != self.bodyType or self.market.mode == "BOTH":
                raise ValueError("Local vehicles require matching Market settings")
        elif self.market and self.market.category not in ("MEDIUM_TRUCK", "HEAVY_TRUCK"):
            raise ValueError("Select a medium or heavy truck category")
        if self.allowLoadSharing and self.market and self.market.mode == "MARKET":
            raise ValueError("Shared freight requires freight participation")
        if self.allowLoadSharing and (self.volumeCapacityM3 is None or self.volumeCapacityM3 <= 0):
            raise ValueError("Enter cargo volume capacity before allowing shared loads")
        if (
            self.availableFrom.tzinfo is None
            or self.availableTo.tzinfo is None
            or self.availableFrom > self.availableTo
        ):
            raise ValueError("Use ordered, timezone-aware availability dates")
        return self


class Match(Input):
    id: str = Field(min_length=1, max_length=80)
    loadId: str
    truckPostingId: str
    score: float = Field(ge=0, le=100)
    breakdown: list[dict]
    hardFilterResults: list[dict]
    status: Literal[
        "SUGGESTED", "OFFERED", "ACCEPTED", "CONFIRMED", "REJECTED", "WITHDRAWN", "EXPIRED"
    ]
    initiatedBy: Literal["FREIGHT_OWNER", "TRANSPORTER", "SYSTEM"]
    fleetPlanRank: int | None = Field(default=None, ge=1)
    operatorEligibleCount: int | None = Field(default=None, ge=1)
    operatorAverageScore: float | None = Field(default=None, ge=0, le=100)
    recommendedAllocation: int | None = Field(default=None, ge=0)
    selectedForFleetPlan: bool | None = None
    operatorCoveragePct: float | None = Field(default=None, ge=0, le=100)
    companyRating: float | None = Field(default=None, ge=0, le=5)
    agreedRate: Money | None = None
    expiresAt: datetime
    createdAt: datetime
    confirmedByOwnerAt: str | None = None
    confirmedByTransporterAt: str | None = None
    rejectionReason: str | None = None
    excludedFromRematch: bool | None = None
    rejectedAt: str | None = None
    rejectedByUserId: str | None = Field(default=None, max_length=80)
    # Authoritative offer linkage written by the match command service. These
    # fields are returned in snapshots and must survive client round-trips;
    # lifecycle changes remain protected by the domain sync service.
    activeOfferId: str | None = Field(default=None, max_length=80)
    offerRevision: int | None = Field(default=None, ge=1)
    termsHash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class Record(Input):
    id: str = Field(min_length=1, max_length=80)


class Rating(Record):
    tripId: str
    raterId: str
    rateeId: str
    driverId: str | None = Field(default=None, max_length=80)
    stars: int = Field(ge=1, le=5)
    tags: list[str] = Field(default_factory=list, max_length=20)
    comment: str | None = Field(default=None, max_length=4000)
    createdAt: str


class Dispute(Record):
    tripId: str
    raisedById: str
    category: Literal["NON_ARRIVAL", "DAMAGE", "RATE_DISAGREEMENT", "DELAY", "CONDUCT", "OTHER"]
    description: str = Field(min_length=1, max_length=4000)
    status: Literal["OPEN", "UNDER_REVIEW", "RESOLVED", "DISMISSED"]
    resolutionNote: str | None = Field(default=None, max_length=4000)
    createdAt: str
    resolvedAt: str | None = None


class Reservation(Record):
    truckId: str
    loadId: str
    transporterId: str
    status: Literal["RESERVED", "RELEASED", "CONSUMED"]
    createdAt: str


class Fuel(Record):
    truckId: str
    transporterId: str
    driverId: str | None = None
    litres: float = Field(gt=0, le=5000)
    cost: Money
    odometerKm: float | None = Field(default=None, ge=0)
    station: str | None = None
    note: str | None = None
    filledAt: datetime
    createdAt: str


class Maintenance(Record):
    truckId: str
    transporterId: str
    driverId: str | None = None
    kind: Literal["SERVICE", "INSPECTION", "REPAIR", "TYRES", "LICENCE", "OTHER"]
    title: str = Field(min_length=1, max_length=300)
    dueDate: str
    status: Literal["SCHEDULED", "DONE"]
    cost: Money | None = None
    note: str | None = None
    completedAt: str | None = None
    createdAt: str


class ProofInput(Input):
    recipientName: str = Field(min_length=1, max_length=200)
    signature: str | None = Field(default=None, max_length=500000)
    photoName: str | None = Field(default=None, max_length=200)
    photoUrl: str | None = Field(default=None, max_length=300)
    note: str | None = Field(default=None, max_length=4000)


class Proof(ProofInput):
    id: str = Field(min_length=1, max_length=80)
    tripId: str
    loadId: str
    capturedAt: str
    kind: Literal["PICKUP", "DELIVERY"] = "DELIVERY"
    location: dict | None = None


class Command(Input):
    loadId: str
    truckId: str | None = None
    tripId: str | None = Field(default=None, max_length=80)
    proof: ProofInput | None = None
    offerId: str | None = Field(default=None, max_length=80)
    revision: int | None = Field(default=None, ge=1)
    termsHash: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")


class IncidentReport(Input):
    loadId: str = Field(max_length=80)
    kind: Literal["DELAY", "BREAKDOWN", "ACCIDENT", "NO_SHOW", "CARGO_ISSUE", "ROUTE_OBSTRUCTION"]
    description: str = Field(min_length=5, max_length=4000)
    delayMinutes: int | None = Field(default=None, ge=5, le=1440)


class TripCancellation(Input):
    loadId: str = Field(max_length=80)
    truckId: str | None = Field(default=None, max_length=80)
    reason: str = Field(min_length=5, max_length=2000)


class IncidentAction(Input):
    incidentId: str = Field(max_length=80)
    action: Literal[
        "ACKNOWLEDGE",
        "ASSIGN",
        "BEGIN_RESOLUTION",
        "RESOLVE",
        "RESUME_TRIP",
        "REOPEN_LOAD",
        "UPDATE_ETA",
    ]
    assigneeId: str | None = Field(default=None, max_length=80)
    note: str | None = Field(default=None, max_length=4000)
    etaMinutes: int | None = Field(default=None, ge=5, le=1440)


class InvoiceAction(Input):
    invoiceId: str = Field(max_length=80)
    action: Literal["RECORD_PAYMENT", "RELEASE_PAYOUT", "VOID"]
    reference: str = Field(min_length=3, max_length=200)
    note: str | None = Field(default=None, max_length=2000)


class DispatchAction(Input):
    tripId: str = Field(max_length=80)
    dispatchId: str | None = Field(default=None, max_length=80)
    action: Literal["ASSIGN", "ACCEPT", "DECLINE", "CANCEL"]
    driverEmail: str | None = Field(default=None, max_length=254)
    note: str | None = Field(default=None, max_length=1000)


class ConversationId(Input):
    conversationId: str = Field(max_length=80)


class MessageSend(ConversationId):
    text: str = Field(default="", max_length=4000)
    clientMessageId: str | None = Field(default=None, min_length=8, max_length=100)
    attachmentUrl: str | None = Field(default=None, max_length=300)
    attachmentName: str | None = Field(default=None, max_length=200)

    @model_validator(mode="after")
    def content(self):
        if not self.text.strip() and not self.attachmentUrl:
            raise ValueError("Message text or attachment is required")
        return self


class OfferPrepare(Input):
    loadId: str = Field(max_length=80)
    truckId: str = Field(max_length=80)
    journeyRouteToken: str = Field(max_length=500000)
    deadheadRouteToken: str | None = Field(default=None, max_length=500000)


class Delta(Input):
    upserts: dict[str, list[dict]]
    deleteIds: dict[str, list[str]]

    @model_validator(mode="after")
    def bounded(self):
        allowed = {
            "loads",
            "trucks",
            "matches",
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
        }
        if (set(self.upserts) | set(self.deleteIds)) - allowed or sum(
            map(len, self.upserts.values())
        ) + sum(map(len, self.deleteIds.values())) > 500:
            raise ValueError("Invalid or oversized snapshot delta")
        return self


SCHEMAS = {
    "loads": Load,
    "trucks": Truck,
    "matches": Match,
    "ratings": Rating,
    "disputes": Dispute,
    "reservations": Reservation,
    "fuelLogs": Fuel,
    "maintenance": Maintenance,
    "proofs": Proof,
}


class CargoInput(Input):
    cargoType: Cargo


class Quote(CargoInput):
    distanceKm: float = Field(ge=0, le=30000, allow_inf_nan=False)
    weightKg: float = Field(gt=0, le=200000, allow_inf_nan=False)


class Distance(Input):
    a: Place
    b: Place


class Score(Input):
    load: Load
    trucks: list[Truck] = Field(max_length=500)
    operators: list[dict] = Field(max_length=500)
    owner: dict


class RouteInput(Input):
    origin: Coordinates
    destination: Coordinates
    waypoints: list[Coordinates] = Field(default_factory=list, max_length=18)


class Autocomplete(Input):
    query: str = Field(min_length=1, max_length=200)
    sessionToken: str | None = Field(default=None, max_length=100)


class Details(Input):
    placeId: str = Field(min_length=1, max_length=300)
    sessionToken: str | None = Field(default=None, max_length=100)


class ReverseGeocode(Coordinates):
    pass


class Phone(Input):
    raw: str = Field(max_length=50)


class Limit(Input):
    limit: int = Field(default=50, ge=1, le=200)


class Read(Input):
    ids: list[str] | None = Field(default=None, max_length=200)


class Hook(Input):
    url: str = Field(max_length=2000)
    events: list[str] = Field(min_length=1, max_length=30)


class Id(Input):
    id: str


class Active(Id):
    active: bool


class TrackingLink(Input):
    loadId: str


class TrackingView(Input):
    token: str = Field(max_length=1000)
