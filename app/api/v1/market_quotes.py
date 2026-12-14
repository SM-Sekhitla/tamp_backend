"""Private Market negotiations. Agreed prices do not allocate fleet capacity."""

import base64
import secrets
from datetime import timedelta
from io import BytesIO
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, Request, UploadFile
from PIL import Image, ImageOps
from pydantic import EmailStr, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.api.deps import current_party
from app.api.v1.market import MarketSearch, options
from app.core.config import settings
from app.core.errors import AppError, require
from app.core.security import new_id, now, token_hash
from app.db.models import EmailCode, MarketRequest
from app.db.session import get_session
from app.schemas.auth import Input
from app.schemas.domain import Coordinates, RouteInput
from app.services import email, maps, market_booking, market_finance
from app.services.market_matching import individual_driver
from app.services.matching import dt
from app.services.rbac import require_permission
from app.services.records import put
from app.services.storage import _scan_for_malware

router = APIRouter(prefix="/api/v1/market", tags=["market"])


class Contact(Input):
    email: EmailStr


class Proposal(Contact):
    name: str = Field(min_length=1, max_length=100)
    mobile: str = Field(default="", max_length=25)
    notes: str = Field(default="", max_length=1000)
    pickupLabel: str = Field(min_length=1, max_length=300)
    deliveryLabel: str = Field(min_length=1, max_length=300)
    code: str = Field(pattern=r"^\d{6}$")
    search: MarketSearch
    listings: list[str] = Field(min_length=1, max_length=3)
    price: int | None = Field(default=None, strict=True, gt=0, le=1000000000)


class Decision(Input):
    listing: str
    version: int = Field(ge=1)
    action: Literal["accept", "counter", "decline"]
    price: int | None = Field(default=None, strict=True, gt=0, le=1000000000)
    hours: int = Field(default=24, ge=1, le=48)


def access(ref):
    return token_hash("market-guest:" + ref)


def notify(db, owner, ref, title):
    active = db.info.pop("active_organisation_id", None)
    put(
        db,
        "notifications",
        dict(
            id=new_id("NT"),
            title=title,
            detail=f"TAMP Market · {ref}",
            at=now().isoformat(),
            unread=True,
            tone="info",
            subjectType="MARKET",
            subjectId=ref,
        ),
        owner,
    )

    if active:
        db.info["active_organisation_id"] = active


def send_update(address, ref, subject):
    url = settings.frontend_url.rstrip("/") + "/market#quote=" + ref + "." + access(ref)
    email.send_email(
        address,
        subject,
        f"Manage your private TAMP Market request: {url}",
        email._email_html(
            eyebrow="TAMP Market",
            heading=subject,
            message="Review your Market request, booking and payment status using this private link. Do not share it.",
            button_label="Open TAMP Market",
            button_url=url,
        ),
    )


def key(address):
    return "market:" + token_hash(address.lower())


@router.post("/sendcode")
async def code(contact: Contact, db: AsyncSession = Depends(get_session)):
    identifier = key(contact.email)
    previous = await db.get(EmailCode, identifier)
    require(
        not previous or previous.expires < now() + timedelta(minutes=9),
        "Wait one minute before requesting another code",
        429,
    )
    result = await db.run_sync(email.issue_code, identifier, contact.email)
    await db.commit()
    return result


def thumbnail(content):
    _scan_for_malware(content)
    try:
        with Image.open(BytesIO(content), formats=["JPEG", "PNG", "WEBP"]) as img:
            require(img.width * img.height <= 25000000, "Photo resolution is too large", 400)
            img.thumbnail((960, 960))
            out = BytesIO()
            ImageOps.exif_transpose(img).convert("RGB").save(out, "JPEG", quality=80)
            return base64.b64encode(out.getvalue()).decode()
    except (OSError, ValueError, Image.DecompressionBombError) as exc:
        raise AppError("Invalid cargo photo", 400) from exc


async def eligible(db, search):
    start = now()
    pickup = search.pickup or start
    require(pickup >= start, "Pickup has passed. Search again.", 409)
    route = await maps.route(RouteInput(origin=search.origin, destination=search.destination))
    end = pickup + timedelta(minutes=route["durationMin"])
    return await db.run_sync(options, search, pickup, end, route["distanceKm"], start, True)


@router.post("/requests")
async def create(
    tasks: BackgroundTasks,
    payload: str = Form(),
    photos: list[UploadFile] = File(default=[]),
    db: AsyncSession = Depends(get_session),
):
    try:
        data = Proposal.model_validate_json(payload)
    except ValidationError as exc:
        raise AppError("Check your details, amount and six-digit code", 400) from exc
    require(len(photos) <= 4 and data.name.strip(), "Check your name and photo count", 400)
    address = await db.run_sync(email.consume_code, key(data.email), data.code)
    choices = {v["listing"]: v for v in await eligible(db, data.search)}
    offers = {}
    ref = new_id("MQ")
    expires = min(now() + timedelta(hours=48), data.search.pickup or now() + timedelta(hours=48))
    for listing in data.listings:
        v = choices.get(listing)
        require(v, "Vehicle or price changed. Search again.", 409)
        owner = v["owner"]
        require(owner not in offers, "Choose one vehicle per transporter", 400)
        cents = data.price or round(v["estimateZar"] * 100)
        offers[owner] = dict(
            vehicle=v,
            state="TRANSPORTER",
            expires=expires.isoformat(),
            history=[dict(by="CUSTOMER", price=cents, at=now().isoformat())],
        )
        await db.run_sync(notify, owner, ref, "New Market quote request")
    images = []
    for photo in photos:
        raw = await photo.read(5242881)
        require(len(raw) <= 5242880, "Photo exceeds 5 MB", 413)
        images.append(await run_in_threadpool(thumbnail, raw))
    details = data.model_dump(mode="json", exclude={"code", "email", "listings", "price"})
    details["commission"] = market_finance.rate()
    row = MarketRequest(
        id=ref, email=address, expires=expires, photos=images, data={**details, "offers": offers}
    )
    db.add(row)
    await db.commit()
    tasks.add_task(send_update, address, ref, "Your Market request was sent")
    return {"link": ref + "." + access(ref)}


def state(offer):
    if offer["state"] in ("CUSTOMER", "TRANSPORTER") and dt(offer["expires"]) <= now():
        return "EXPIRED"
    return offer["state"]


def view(row, owner=None):
    data = row.data
    visible = []
    for participant, offer in data["offers"].items():
        if owner and participant != owner:
            continue
        vehicle = {
            k: v for k, v in offer["vehicle"].items() if k not in ("owner", "truck", "registration")
        }
        if owner:
            vehicle["registration"] = offer["vehicle"]["registration"]
        item = {**offer, "state": state(offer), "vehicle": vehicle}
        if owner and "commission" in data:
            item["split"] = market_finance.split(offer["history"][-1]["price"], data["commission"])
        visible.append(item)
    return dict(
        id=row.id,
        pickup=data["pickupLabel"],
        delivery=data["deliveryLabel"],
        notes=data["notes"],
        search=data["search"],
        offers=visible,
        booking=market_booking.visible(row, owner),
    )


async def provider(db, request, write=False):
    user = await db.run_sync(current_party, request)
    require(individual_driver(user.data), "Market is for individual drivers only")
    await db.run_sync(require_permission, user, "matches.manage" if write else "matches.read")
    return user.id


@router.get("/inbox")
async def inbox(request: Request, db: AsyncSession = Depends(get_session)):
    owner = await provider(db, request)
    rows = await db.scalars(
        select(MarketRequest)
        .where(MarketRequest.data["offers"][owner].is_not(None))
        .order_by(MarketRequest.expires.desc())
    )
    return [view(row, owner) for row in rows if owner in row.data["offers"]]


async def participant(db, request, ref, write=False):
    token = request.headers.get("X-Market-Key")
    owner = None
    if token:
        require(secrets.compare_digest(token, access(ref)), "Invalid private link", 403)
    else:
        owner = await provider(db, request, write)
    row = await db.get(MarketRequest, ref, with_for_update=write)
    require(row and (not owner or owner in row.data["offers"]), "Request unavailable", 404)
    require(market_booking.link_valid(row), "This request link has expired", 410)
    return row, owner


@router.get("/requests/{ref}")
async def review(ref: str, request: Request, db: AsyncSession = Depends(get_session)):
    row, owner = await participant(db, request, ref)
    if not owner:
        return view(row)
    await db.refresh(row, ["photos"])
    return {**view(row, owner), "photos": row.photos}


@router.post("/requests/{ref}")
async def decide(
    ref: str,
    decision: Decision,
    request: Request,
    tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_session),
):
    row, owner = await participant(db, request, ref, True)
    offers = row.data["offers"]
    target = next(
        (k for k, v in offers.items() if v["vehicle"]["listing"] == decision.listing), None
    )
    require(target and (not owner or owner == target))
    offer = offers[target]
    side = "TRANSPORTER" if owner else "CUSTOMER"
    require(
        state(offer) == side and len(offer["history"]) == decision.version,
        "Offer changed or expired. Refresh to review.",
        409,
    )
    if decision.action != "decline":
        from app.db.models import User

        driver = await db.get(User, target)
        require(
            driver
            and individual_driver(driver.data)
            and offer["vehicle"]["category"] != "HEAVY_TRUCK"
            and offer["vehicle"]["payloadKg"] <= 8000,
            "This listing is no longer eligible",
            409,
        )
    if decision.action == "decline":
        offer["state"] = "DECLINED"
    elif decision.action == "counter":
        require(
            decision.price and decision.price != offer["history"][-1]["price"],
            "Enter a different price",
            400,
        )
        offer["history"].append(dict(by=side, price=decision.price, at=now().isoformat()))
        offer["state"] = "CUSTOMER" if owner else "TRANSPORTER"
        offer["expires"] = min(row.expires, now() + timedelta(hours=decision.hours)).isoformat()
    else:
        truck = await market_booking.reserve(db, row, target, offer)
        choices = await eligible(db, MarketSearch.model_validate(row.data["search"]))
        require(
            any(v["listing"] == decision.listing for v in choices),
            "Vehicle or rate changed. Search again.",
            409,
        )
        require(state(offer) == side, "Offer expired", 409)
        truck.data = {**truck.data, "status": "RESERVED"}
        offer["state"] = "AGREED"
        offer["agreedAt"] = now().isoformat()
        for other, value in offers.items():
            if state(value) in ("TRANSPORTER", "CUSTOMER"):
                value["state"] = "CLOSED"
                await db.run_sync(notify, other, ref, "Market request closed")
    from sqlalchemy.orm.attributes import flag_modified

    flag_modified(row, "data")
    title = {
        "accept": "Market booking confirmed",
        "counter": "New Market counteroffer",
        "decline": "Market offer declined",
    }[decision.action]
    if owner or decision.action == "accept":
        tasks.add_task(send_update, row.email, ref, title)
    if not owner or decision.action == "accept":
        await db.run_sync(notify, target, ref, title)
    result = view(row, owner)
    await db.commit()
    return result


class TripCommand(Input):
    action: Literal[
        "TO_PICKUP",
        "AT_PICKUP",
        "LOADED",
        "IN_TRANSIT",
        "AT_DELIVERY",
        "DELIVERED",
        "CANCELLED",
        "GPS",
        "RATE",
        "RESEND",
    ]
    code: str | None = Field(default=None, pattern=r"^[0-9]{6}$")
    position: Coordinates | None = None
    reason: str = Field(default="", max_length=300)
    rating: int | None = Field(default=None, strict=True, ge=1, le=5)


@router.post("/requests/{ref}/trip")
async def trip(
    ref: str,
    command: TripCommand,
    request: Request,
    tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_session),
):
    row, owner = await participant(db, request, ref, True)
    result = await market_booking.change(db, row, owner, command)
    if command.action in ("CANCELLED", "DELIVERED", "RATE"):
        title = {
            "CANCELLED": "Booking cancelled",
            "DELIVERED": "Delivery confirmed",
            "RATE": "New Market rating",
        }[command.action]
        await db.run_sync(notify, row.data["booking"]["driver"], ref, title)
        if command.action != "RATE":
            tasks.add_task(send_update, row.email, ref, title)
    await db.commit()
    return result


@router.get("/requests/{ref}/pictures/{kind}")
async def picture(
    ref: str,
    kind: Literal["photo", "avatar"],
    request: Request,
    db: AsyncSession = Depends(get_session),
):
    from pathlib import Path

    from fastapi.responses import FileResponse

    from app.db.models import MODELS

    row, owner = await participant(db, request, ref)
    b = row.data.get("booking")
    require(not owner and b and b["stage"] not in market_booking.CLOSED)
    url = b.get(kind) or ""
    require(url.startswith("/api/uploads/"), "Photo unavailable", 404)
    upload = await db.get(MODELS["uploads"], url.removeprefix("/api/uploads/"))
    require(
        upload
        and upload.owner_id == b["driver"]
        and upload.data["kind"] == ("AVATAR" if kind == "avatar" else "TRUCK_PHOTO")
        and upload.data["contentType"] == "image/jpeg",
        "Photo unavailable",
        404,
    )
    return FileResponse(
        Path(settings.upload_path) / upload.id,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, no-store"},
    )


@router.get("/requests/{ref}/route")
async def route_preview(ref: str, request: Request, db: AsyncSession = Depends(get_session)):
    row, owner = await participant(db, request, ref)
    booking = market_booking.visible(row, owner)
    require(booking and booking["stage"] not in market_booking.CLOSED)
    search = row.data["search"]
    end = search["destination"]
    point = booking.get("position")
    start = search["origin"]
    if point:
        start = {key: point[key] for key in ("lat", "lng")}
        if booking["stage"] in ("TO_PICKUP", "AT_PICKUP"):
            end = search["origin"]
    route = await maps.route(RouteInput(origin=start, destination=end))
    return {key: route[key] for key in ("geometry", "durationMin", "distanceKm", "provider")}


@router.post("/requests/{ref}/payment")
async def report_payment(
    ref: str,
    request: Request,
    payload: market_finance.PaymentReport,
    db: AsyncSession = Depends(get_session),
):
    row, owner = await participant(db, request, ref, True)
    require(not owner)
    market_finance.report(row, payload.reference)
    await db.commit()
    return {"ok": True}


@router.get("/finance")
async def market_invoices(request: Request, db: AsyncSession = Depends(get_session)):
    return await db.run_sync(market_finance.invoices, request)


@router.post("/finance/{ref}")
async def reconcile(
    ref: str,
    payload: market_finance.FinanceCommand,
    request: Request,
    tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_session),
):
    driver, address = await db.run_sync(market_finance.settle, request, ref, payload)
    title = {
        "RECORD_REFUND": "Market refund recorded",
        "RECORD_PAYMENT": "Market payment confirmed",
        "RELEASE_PAYOUT": "Driver payout recorded",
        "HOLD": "Market settlement on hold",
        "RELEASE_HOLD": "Market hold removed",
        "REJECT_REPORT": "Please check your Market payment reference",
    }[payload.action]
    if payload.action != "REJECT_REPORT":
        await db.run_sync(notify, driver, ref, title)
    if payload.action in ("RECORD_PAYMENT", "REJECT_REPORT", "RECORD_REFUND"):
        tasks.add_task(send_update, address, ref, title)
    await db.commit()
    return {"ok": True}


@router.post("/requests/{ref}/case")
async def file_case(
    ref: str,
    payload: market_finance.Complaint,
    request: Request,
    tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_session),
):
    row, owner = await participant(db, request, ref, True)
    market_finance.file_case(row, owner, payload)
    title = "Market booking issue reported"
    await db.run_sync(notify, row.data["booking"]["driver"], ref, title)
    tasks.add_task(send_update, row.email, ref, title)
    await db.commit()
    return {"ok": True}


@router.get("/cases")
async def cases(request: Request, db: AsyncSession = Depends(get_session)):
    return await db.run_sync(market_finance.cases, request)


@router.post("/cases/{ref}")
async def decide_case(
    ref: str,
    payload: market_finance.Decision,
    request: Request,
    tasks: BackgroundTasks,
    db: AsyncSession = Depends(get_session),
):
    driver, address = await db.run_sync(market_finance.decide, request, ref, payload)
    title = "Market refund approved" if payload.amount else "Market issue resolved"
    await db.run_sync(notify, driver, ref, title)
    tasks.add_task(send_update, address, ref, title)
    await db.commit()
    return {"ok": True}
