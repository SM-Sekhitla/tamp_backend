"""One private trip per accepted Market request. Prices are in cents."""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.core.errors import require
from app.core.security import new_id, now
from app.db.models import MODELS, MarketRequest, ReturnLoadReservation, User
from app.services import email, market_finance
from app.services.matching import dt

STEPS = ("BOOKED", "TO_PICKUP", "AT_PICKUP", "LOADED", "IN_TRANSIT", "AT_DELIVERY", "DELIVERED")
CLOSED = ("DELIVERED", "CANCELLED")


def visible(row, owner):
    b = row.data.get("booking")
    if not b or (owner and b["driver"] != owner):
        return None
    public = {
        k: v
        for k, v in b.items()
        if k not in ("driver", "truck", "avatar", "photo", "phone", "mobile", "invoice")
    }
    public["customer"] = row.data.get("name")
    public["invoice"] = market_finance.display(b, owner)
    if owner:
        public.pop("testCode", None)
    if b["stage"] not in CLOSED:
        public["contact"] = b.get("mobile" if owner else "phone")
        public["pictures"] = [key for key in ("avatar", "photo") if b.get(key)]
    return public


async def reserve(db, row, owner, offer):
    driver = await db.get(User, owner, with_for_update=True, populate_existing=True)
    truck = await db.get(
        MODELS["trucks"], offer["vehicle"]["truck"], with_for_update=True, populate_existing=True
    )
    require(
        truck and truck.owner_id == owner and truck.data["status"] == "AVAILABLE",
        "Vehicle already committed",
        409,
    )
    active = await db.scalar(
        select(MarketRequest.id).where(
            MarketRequest.data["booking"]["driver"].as_string() == owner,
            MarketRequest.data["booking"]["stage"].as_string().not_in(CLOSED),
        )
    )
    require(not active, "Driver already has a Market booking", 409)
    future = await db.scalar(
        select(ReturnLoadReservation.id).where(
            ReturnLoadReservation.truck_id == truck.id, ReturnLoadReservation.status == "RESERVED"
        )
    )
    require(not future, "Vehicle has a return load reservation", 409)
    user = driver.data
    row.data["booking"] = dict(
        id=new_id("MB"),
        driver=owner,
        truck=truck.id,
        name=user.get("contactName") or "Individual driver",
        phone=user.get("phone"),
        mobile=row.data.get("mobile"),
        avatar=user.get("avatarUrl"),
        photo=(truck.data.get("photos") or [None])[0],
        registration=truck.data.get("registration"),
        price=offer["history"][-1]["price"],
        stage="BOOKED",
        events=[dict(stage="BOOKED", at=now().isoformat())],
    )
    return truck


def record(b, stage):
    b["stage"] = stage
    b["events"].append(dict(stage=stage, at=now().isoformat()))
    if stage in CLOSED:
        b.pop("position", None)


async def change(db, row, owner, command):
    b = row.data.get("booking")
    require(b and (not owner or owner == b["driver"]), "Booking unavailable", 404)
    stage = b["stage"]
    action = command.action
    code_key = "market-delivery:" + b["id"]
    if action == "RATE":
        require(not owner and stage == "DELIVERED" and command.rating)
        require("rating" not in b, "Already rated", 409)
        driver = await db.get(User, b["driver"], with_for_update=True)
        count = driver.data.get("ratingCount") or 0
        total = (driver.data.get("ratingAvg") or 0) * count + command.rating
        driver.data = {
            **driver.data,
            "ratingCount": count + 1,
            "ratingAvg": round(total / (count + 1), 2),
        }
        b["rating"] = command.rating
    elif action == "RESEND":
        from app.db.models import EmailCode

        require(not owner and stage == "AT_DELIVERY")
        previous = await db.get(EmailCode, code_key)
        require(
            not previous or previous.expires <= now() + timedelta(minutes=9),
            "Wait one minute before requesting another code",
            429,
        )
        result = await db.run_sync(email.issue_code, code_key, row.email, purpose="delivery")
        if result.get("devCode"):
            b["testCode"] = result["devCode"]
            flag_modified(row, "data")
        return {"ok": True}
    elif action == "GPS":
        require(owner and stage in STEPS[1:-1] and command.position)
        b["position"] = {**command.position.model_dump(), "at": now().isoformat()}
    else:
        require(stage not in CLOSED, "This job is closed", 409)
        if action == "CANCELLED":
            require(
                stage in STEPS[:3],
                "Cancellation is only available before loading",
                409,
            )
            reason = command.reason.strip()
            require(len(reason) >= 3, "Enter a cancellation reason", 400)
            b["cancellation"] = dict(
                by="Driver" if owner else "Customer", reason=reason, at=now().isoformat()
            )
        else:
            require(owner)
            require(
                action == STEPS[STEPS.index(stage) + 1],
                "Job has already changed. Refresh the page.",
                409,
            )
        truck = await db.get(MODELS["trucks"], b["truck"], with_for_update=True)
        require(
            truck
            and truck.owner_id == b["driver"]
            and truck.data["status"] == ("RESERVED" if stage == "BOOKED" else "ON_TRIP"),
            "Vehicle assignment changed",
            409,
        )
        if action == "AT_DELIVERY":
            result = await db.run_sync(email.issue_code, code_key, row.email, purpose="delivery")
            if result.get("devCode"):
                b["testCode"] = result["devCode"]
        if action == "DELIVERED":
            require(command.code, "Enter the delivery code", 400)
            await db.run_sync(email.consume_code, code_key, command.code)
            b.pop("testCode", None)
            market_finance.issue(row, b)
        record(b, action)
        truck.data = {**truck.data, "status": "AVAILABLE" if action in CLOSED else "ON_TRIP"}
        if action == "DELIVERED":
            truck.data = {
                **truck.data,
                "currentLocation": {
                    **row.data["search"]["destination"],
                    "province": "",
                    "label": row.data["deliveryLabel"],
                },
            }
    flag_modified(row, "data")
    return {"ok": True}


def link_valid(row):
    b = row.data.get("booking")
    if b:
        inv = b.get("invoice")
        case = b.get("case", {})
        if case.get("status") in ("OPEN", "REFUND_PENDING") or (
            case.get("resolvedAt") and now() < dt(case["resolvedAt"]) + timedelta(days=7)
        ):
            return True
        if inv and now() < dt(inv.get("paidAt") or inv["dueAt"]) + timedelta(days=7):
            return True
        return b["stage"] not in CLOSED or now() < dt(b["events"][-1]["at"]) + timedelta(days=7)
    return now() < row.expires + timedelta(days=7)
