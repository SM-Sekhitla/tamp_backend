from datetime import date, datetime, timezone

from sqlalchemy import select

from app.core.security import iso, new_id
from app.db.models import MODELS, OrganisationMembership, UserRole


def notify_user(db, user_id, *, title, detail, subject_type, subject_id, tone="info", organisation_id=None):
    """Create a private notification in the recipient's tenant, not the actor's."""
    if organisation_id is None:
        from app.db.models import User
        from app.services.rbac import primary_organisation_id

        user = db.get(User, user_id)
        organisation_id = primary_organisation_id(db, user) if user else None
    ident = new_id("NT")
    db.add(
        MODELS["notifications"](
            id=ident,
            owner_id=user_id,
            organisation_id=organisation_id,
            data={
                "id": ident,
                "title": title,
                "detail": detail,
                "at": iso(),
                "unread": True,
                "tone": tone,
                "subjectType": subject_type,
                "subjectId": subject_id,
            },
        )
    )
    db.flush()
    return ident


def notify_organisation(
    db,
    organisation_id,
    *,
    title,
    detail,
    subject_type,
    subject_id,
    tone="info",
    role_ids=None,
):
    """Create a separate notification for each eligible member of one organisation.

    Separate rows keep read/unread state private to each account while the
    organisation_id prevents a notification leaking into another active tenant.
    """
    member_ids = set(
        db.scalars(
            select(OrganisationMembership.user_id).where(
                OrganisationMembership.organisation_id == organisation_id,
                OrganisationMembership.status == "ACTIVE",
            )
        )
    )
    if role_ids:
        member_ids &= set(
            db.scalars(
                select(UserRole.user_id).where(
                    UserRole.organisation_id == organisation_id,
                    UserRole.role_id.in_(role_ids),
                )
            )
        )
    model = MODELS["notifications"]
    for user_id in member_ids:
        ident = new_id("NT")
        db.add(
            model(
                id=ident,
                owner_id=user_id,
                organisation_id=organisation_id,
                data={
                    "id": ident,
                    "title": title,
                    "detail": detail,
                    "at": iso(),
                    "unread": True,
                    "tone": tone,
                    "subjectType": subject_type,
                    "subjectId": subject_id,
                },
            )
        )
    db.flush()
    return len(member_ids)


def create_licence_expiry_notifications(db, *, today: date | None = None) -> int:
    """Create tenant-scoped vehicle licence reminders without duplicates.

    Every active member of the organisation receives their own notification
    row. This deliberately uses the truck record's organisation_id rather than
    the actor/session organisation, because the worker runs outside a request.
    """
    today = today or datetime.now(timezone.utc).date()
    model = MODELS["notifications"]
    created = 0

    for truck_row in db.scalars(select(MODELS["trucks"])):
        organisation_id = truck_row.organisation_id
        expiry_value = truck_row.data.get("licenceExpiry")
        if not organisation_id or not expiry_value:
            continue
        try:
            expiry = datetime.fromisoformat(expiry_value.replace("Z", "+00:00")).date()
        except (TypeError, ValueError):
            continue

        days = (expiry - today).days
        if days > 30:
            continue
        if days < 0:
            title = "Vehicle licence expired"
            detail = f"{truck_row.data['registration']} licence expired on {expiry.isoformat()}."
            tone = "warning"
            reminder_key = "expired"
        else:
            title = "Vehicle licence expiring"
            detail = (
                f"{truck_row.data['registration']} licence expires on {expiry.isoformat()} "
                f"({days} day{'s' if days != 1 else ''} remaining)."
            )
            tone = "warning" if days <= 7 else "info"
            reminder_key = "30-days"

        # The key makes the worker idempotent while allowing a later 'expired'
        # reminder after the earlier 30-day warning.
        event_key = f"licence:{truck_row.id}:{expiry.isoformat()}:{reminder_key}"
        exists = db.scalar(
            select(model.id).where(
                model.organisation_id == organisation_id,
                model.data["eventKey"].as_string() == event_key,
            ).limit(1)
        )
        if exists:
            continue

        created += notify_organisation(
            db,
            organisation_id,
            title=title,
            detail=detail,
            subject_type="TRUCK",
            subject_id=truck_row.id,
            tone=tone,
        )
        # Stamp the rows created for this organisation/subject so subsequent
        # worker passes can recognise the reminder.
        for notification in db.scalars(
            select(model).where(
                model.organisation_id == organisation_id,
                model.data["subjectId"].as_string() == truck_row.id,
                model.data["title"].as_string() == title,
            )
        ):
            if "eventKey" not in notification.data:
                notification.data = {**notification.data, "eventKey": event_key}
    db.flush()
    return created


def create_driver_document_expiry_notifications(db, *, today: date | None = None) -> int:
    """Notify only the driver's carrier organisation about expiring compliance files."""
    today = today or datetime.now(timezone.utc).date()
    model = MODELS["notifications"]
    created = 0
    labels = {
        "DRIVING_LICENCE": "Driving licence",
        "PRDP": "Professional Driving Permit",
        "MEDICAL_CERTIFICATE": "Medical certificate",
        "IDENTITY_DOCUMENT": "Identity document",
        "EMPLOYMENT_CONTRACT": "Employment contract",
    }
    for row in db.scalars(select(MODELS["driverDocuments"])):
        expiry_value = row.data.get("expiresAt")
        if not row.organisation_id or not expiry_value or row.data.get("status") == "REMOVED":
            continue
        try:
            expiry = datetime.fromisoformat(expiry_value.replace("Z", "+00:00")).date()
        except (TypeError, ValueError):
            continue
        days = (expiry - today).days
        if days > 30:
            continue
        expired = days < 0
        label = labels.get(row.data.get("documentType"), "Driver document")
        title = f"{label} {'expired' if expired else 'expiring'}"
        driver_name = row.data.get("driverName", "A driver")
        detail = (
            f"{driver_name}'s {label.lower()} expired on {expiry.isoformat()}."
            if expired
            else f"{driver_name}'s {label.lower()} expires on {expiry.isoformat()} ({days} day{'s' if days != 1 else ''} remaining)."
        )
        event_key = f"driver-document:{row.id}:{expiry.isoformat()}:{'expired' if expired else '30-days'}"
        exists = db.scalar(
            select(model.id).where(
                model.organisation_id == row.organisation_id,
                model.data["eventKey"].as_string() == event_key,
            ).limit(1)
        )
        if exists:
            continue
        before = set(db.scalars(select(model.id)))
        created += notify_organisation(
            db,
            row.organisation_id,
            title=title,
            detail=detail,
            subject_type="DRIVER_DOCUMENT",
            subject_id=row.id,
            tone="warning" if expired or days <= 7 else "info",
            role_ids={"ROLE-TRANSPORTER", "ROLE-DISPATCHER"},
        )
        for notification in db.scalars(select(model).where(model.id.not_in(before))):
            notification.data = {**notification.data, "eventKey": event_key}
    db.flush()
    return created


def create_compliance_expiry_notifications(db, *, today: date | None = None) -> int:
    return create_licence_expiry_notifications(db, today=today) + create_driver_document_expiry_notifications(db, today=today)


def create_return_match_notifications(db):
    """One private inbox alert per truck/current-trip/return-load combination.

    Score and ETA refreshes never create another alert for the same opportunity.
    Runs independently of whether the transporter has Engagements open.
    """
    import hashlib

    from app.core.security import now
    from app.db.models import PlatformSetting
    from app.services.domain import lock_domain
    from app.services.return_loads import list_recommendations

    lock_domain(db)
    trucks = MODELS["trucks"]
    organisations = list(db.scalars(select(trucks.organisation_id).where(
        trucks.organisation_id.is_not(None)).distinct()))
    previous_org = db.info.get("active_organisation_id")
    delivered = 0
    try:
        for organisation_id in organisations:
            db.info["active_organisation_id"] = organisation_id
            for item in list_recommendations(db, None)["items"]:
                fingerprint = hashlib.sha256(
                    f"{organisation_id}:{item['truckId']}:{item['tripId']}:{item['loadId']}".encode()
                ).hexdigest()
                key = f"return-match:{fingerprint}"
                if db.get(PlatformSetting, key):
                    continue
                recipients = notify_organisation(db, organisation_id,
                    title="Return-load match available",
                    detail=f"{item['registration']} · {item['origin']['label']} → {item['destination']['label']}. Review this next-job opportunity in Engagements → Return loads.",
                    subject_type="RETURN_MATCH", subject_id=item["loadId"],
                    role_ids={"ROLE-TRANSPORTER", "ROLE-DISPATCHER"})
                if recipients:
                    db.add(PlatformSetting(key=key, value={"notified": True}, updated_at=now()))
                    db.flush()
                    delivered += recipients
    finally:
        db.info["active_organisation_id"] = previous_org
    return delivered
