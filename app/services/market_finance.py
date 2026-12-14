"""Market EFT reconciliation. Amounts are integer ZAR cents throughout."""

from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal
from typing import Literal

from pydantic import Field
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from app.api.deps import current_party, is_admin
from app.core.config import settings
from app.core.errors import require
from app.core.security import iso, new_id, now
from app.db.models import MarketRequest
from app.schemas.auth import Input
from app.services.domain import audit, lock_domain
from app.services.rbac import require_permission


class PaymentReport(Input):
    reference: str = Field(min_length=3, max_length=80)


class FinanceCommand(PaymentReport):
    action: Literal[
        "RECORD_REFUND", "RECORD_PAYMENT", "RELEASE_PAYOUT", "HOLD", "RELEASE_HOLD", "REJECT_REPORT"
    ]
    amount: int = Field(strict=True, ge=0)
    version: int = Field(strict=True, ge=1)


def rate():
    value = settings.platform_commission_rate
    require(0 <= value < 1, "Check the platform commission rate", 409)
    return value


def split(price, commission):
    fee = int(
        (Decimal(price) * Decimal(str(commission))).quantize(Decimal(1), rounding=ROUND_HALF_UP)
    )
    return dict(rate=commission, fee=fee, net=price - fee)


def issue(row, b):
    if "invoice" in b:
        return
    stamp = now()
    b["invoice"] = dict(
        id=new_id("MI"),
        status="ISSUED",
        total=b["price"],
        **split(b["price"], row.data["commission"] if "commission" in row.data else rate()),
        issuedAt=stamp.isoformat(),
        dueAt=(stamp + timedelta(days=settings.invoice_due_days)).isoformat(),
        events=[dict(action="ISSUED", at=stamp.isoformat())],
    )


def display(b, owner):
    inv = b.get("invoice")
    if not inv:
        return None
    result = {
        k: inv[k]
        for k in ("id", "status", "total", "refunded", "issuedAt", "dueAt", "paidAt")
        if k in inv
    }
    if owner:
        result.update({k: inv[k] for k in ("rate", "fee", "net", "paidOutAt") if k in inv})
        result["held"] = bool(
            inv.get("hold") or b.get("case", {}).get("status") in ("OPEN", "REFUND_PENDING")
        )
    else:
        if inv["status"] == "ISSUED":
            result["instructions"] = settings.market_eft_instructions
            result["reported"] = inv.get("reported")
            result["rejected"] = inv["events"][-1]["action"] == "REJECT_REPORT"
    return result


def report(row, reference):
    b = row.data.get("booking") or {}
    inv = b.get("invoice")
    require(
        b.get("stage") == "DELIVERED"
        and inv
        and inv["status"] == "ISSUED"
        and not inv.get("reported"),
        "Payment already reported or unavailable",
        409,
    )
    require(settings.market_eft_instructions.strip(), "Payment instructions are unavailable", 409)
    require(len(reference.strip()) >= 3, "Enter the bank transaction reference", 400)
    inv["reported"] = reference.strip()
    inv["events"].append(dict(action="REPORTED", at=iso(), reference=reference.strip()))
    flag_modified(row, "data")


def admin(db, request):
    user = current_party(db, request)
    require(is_admin(user), "Finance administrator required")
    require_permission(db, user, "finance.manage")
    return user


def invoices(db, request):
    admin(db, request)
    rows = db.scalars(
        select(MarketRequest)
        .where(MarketRequest.data["booking"]["invoice"]["id"].as_string().is_not(None))
        .order_by(MarketRequest.data["booking"]["invoice"]["issuedAt"].as_string().desc())
    )
    return [
        dict(
            **r.data["booking"]["invoice"],
            case=r.data["booking"].get("case"),
            ref=r.id,
            booking=r.data["booking"]["id"],
            driver=r.data["booking"]["name"],
            driverId=r.data["booking"]["driver"],
            registration=r.data["booking"]["registration"],
        )
        for r in rows
    ]


def settle(db, request, ref, cmd):
    actor = admin(db, request)
    lock_domain(db)
    row = db.get(MarketRequest, ref, with_for_update=True)
    b = row.data.get("booking") if row else None
    require(b and b["stage"] == "DELIVERED" and b.get("invoice"), "Delivered invoice required", 409)
    inv = b["invoice"]
    require(
        inv["status"] not in ("SETTLED", "REFUNDED") and cmd.version == len(inv["events"]),
        "Invoice changed. Refresh and review.",
        409,
    )
    action = cmd.action
    reference = cmd.reference.strip()
    require(len(reference) >= 3, "Enter a reference or reason", 400)
    stamp = iso()
    if action in ("RECORD_PAYMENT", "RELEASE_PAYOUT", "RECORD_REFUND"):
        case = b.get("case", {})
        refund = action == "RECORD_REFUND"
        if refund:
            require(case.get("status") == "REFUND_PENDING", "No approved refund", 409)
        if action == "RELEASE_PAYOUT":
            require(
                case.get("status") not in ("OPEN", "REFUND_PENDING"),
                "Resolve the dispute first",
                409,
            )
        payment = action == "RECORD_PAYMENT"
        require(
            not inv.get("hold") and inv["status"] == ("ISSUED" if payment else "PAID"),
            "Check payment status and holds",
            409,
        )
        require(
            cmd.amount == (case["amount"] if refund else inv["total" if payment else "net"]),
            "Amount must match the full transfer",
            409,
        )
        token = reference.upper()
        recorded = MarketRequest.data["booking"]["invoice"]
        duplicate = db.scalar(
            select(MarketRequest.id).where(
                (recorded["paymentReference"].as_string() == token)
                | (recorded["refundReference"].as_string() == token)
                | (recorded["payoutReference"].as_string() == token)
            )
        )
        require(not duplicate, "Transfer reference already recorded", 409)
        if refund:
            remaining = inv["total"] - cmd.amount
            inv.update(
                status="PAID" if remaining else "REFUNDED",
                refunded=cmd.amount,
                refundReference=token,
                **split(remaining, inv["rate"]),
            )
            case.update(status="REFUNDED", resolvedAt=stamp)
        elif payment:
            inv.update(status="PAID", paidAt=stamp, paymentReference=token)
        else:
            inv.update(status="SETTLED", paidOutAt=stamp, payoutReference=token)
    elif action == "REJECT_REPORT":
        require(inv["status"] == "ISSUED" and inv.get("reported"), "No pending report", 409)
        del inv["reported"]
    elif action == "HOLD":
        require(not inv.get("hold"), "Already held", 409)
        inv["hold"] = reference
    else:
        require(inv.get("hold"), "No hold to release", 409)
        del inv["hold"]
    inv["events"].append(
        dict(
            id=new_id("MTX"),
            action=action,
            at=stamp,
            reference=reference,
            amount=cmd.amount,
            actor=actor.id,
        )
    )
    flag_modified(row, "data")
    audit(db, actor, "MARKET_" + action, "MARKET_INVOICE", inv["id"], f"{action} · {b['id']}")
    return b["driver"], row.email


class Complaint(Input):
    reason: str = Field(min_length=3, max_length=600)


class Decision(Input):
    id: str
    note: str = Field(min_length=3, max_length=600)
    amount: int = Field(strict=True, ge=0)


def file_case(row, owner, payload):
    b = row.data.get("booking")
    require(b and (not owner or owner == b["driver"]), "Booking unavailable", 404)
    require(not b.get("case"), "A case already exists for this booking", 409)
    require(len(payload.reason.strip()) >= 3, "Describe the issue", 400)
    b["case"] = dict(
        id=new_id("MC"),
        by="Driver" if owner else "Customer",
        reason=payload.reason.strip(),
        status="OPEN",
        at=iso(),
    )
    flag_modified(row, "data")


def cases(db, request):
    admin(db, request)
    return [
        dict(
            ref=r.id,
            booking=b["id"],
            driver=b["name"],
            stage=b["stage"],
            case=b["case"],
            invoice=display(b, True),
        )
        for r in db.scalars(
            select(MarketRequest).where(
                MarketRequest.data["booking"]["case"]["status"].as_string() == "OPEN"
            )
        )
        for b in [r.data["booking"]]
    ]


def decide(db, request, ref, cmd):
    actor = admin(db, request)
    row = db.get(MarketRequest, ref, with_for_update=True)
    b = row.data.get("booking", {}) if row else {}
    case = b.get("case", {})
    require(
        case.get("id") == cmd.id and case.get("status") == "OPEN",
        "Case changed. Refresh and review.",
        409,
    )
    require(len(cmd.note.strip()) >= 3, "Enter the resolution", 400)
    if cmd.amount:
        inv = b.get("invoice", {})
        require(
            inv.get("status") == "PAID" and cmd.amount <= inv["total"],
            "Refund requires verified funds before payout",
            409,
        )
        case.update(status="REFUND_PENDING", amount=cmd.amount, approvedAt=iso())
    else:
        case.update(status="RESOLVED", resolvedAt=iso())
    case["note"] = cmd.note.strip()
    flag_modified(row, "data")
    audit(
        db,
        actor,
        "MARKET_" + case["status"],
        "MARKET_CASE",
        cmd.id,
        f"{b['id']} · {cmd.amount} cents",
    )
    return b["driver"], row.email
