from typing import Annotated
from typing import Literal
import asyncio
import inspect
import json
import logging
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    Request,
    Query,
    Response,
    UploadFile,
    WebSocket,
    WebSocketDisconnect,
)
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import delete, select
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import current_party, is_admin
from app.services import market_matching
from app.api.v1 import market_quotes
from app.api.v1.market import router as market_router
from app.api.v1.procedures import REGISTRY, dispatch
from app.core.version import BACKEND_VERSION
from app.core.config import settings
from app.core.errors import AppError, require, validation_message
from app.db.session import get_session
from app.schemas.freight_contracts import ContractArchive, ContractCreate, ContractUpdate, ContractMatching, ContractPublish
from app.schemas.tracking import PositionInput
from app.services.records import needed, rows
from app.services.storage import store

router = APIRouter()
router.include_router(market_router)
router.include_router(market_quotes.router)
logger = logging.getLogger("tamp.api")


class PermissionToggle(BaseModel):
    enabled: bool
    organisationId: str | None = Field(default=None, max_length=80)


class MatchingConfigInput(BaseModel):
    maxPickupRadiusKm: float = Field(ge=10, le=1000)
    minimumScore: float = Field(ge=0, le=100)
    weights: dict[str, float]
    requireValidLicence: bool
    requireDocuments: bool
    requireVerifiedParties: bool


def _system_super_user(db, request):
    party = current_party(db, request)
    require(party.data.get("role") == "system_super_user", "Only the system super user may change platform access", 403)
    return party


@router.get("/api/v1/admin/rbac", tags=["admin"])
async def rbac_configuration(request: Request, db: AsyncSession = Depends(get_session)):
    def read(sync_db):
        from app.db.models import Permission, Role, RolePermission, UserPermissionOverride
        _system_super_user(sync_db, request)
        permissions = list(sync_db.scalars(select(Permission).order_by(Permission.code)))
        roles = list(sync_db.scalars(select(Role).order_by(Role.scope, Role.name)))
        assignments = list(sync_db.scalars(select(RolePermission)))
        active_organisation_id = sync_db.info.get("active_organisation_id")
        override_condition = (
            UserPermissionOverride.organisation_id == active_organisation_id
            if active_organisation_id is not None
            else UserPermissionOverride.organisation_id.is_(None)
        )
        overrides = list(
            sync_db.scalars(select(UserPermissionOverride).where(override_condition))
        )
        overrides_by_user = {}
        for item in overrides:
            overrides_by_user.setdefault(item.user_id, {})[item.permission_code] = item.enabled
        return {
            "permissions": [{"code": item.code, "description": item.description} for item in permissions],
            "roles": [{"id": role.id, "name": role.name, "scope": role.scope, "system": role.system, "permissions": [item.permission_code for item in assignments if item.role_id == role.id]} for role in roles],
            "userOverrides": overrides_by_user,
        }
    return await db.run_sync(read)


@router.put("/api/v1/admin/rbac/roles/{role_id}/permissions/{permission_code:path}", tags=["admin"])
async def set_role_permission(role_id: str, permission_code: str, payload: PermissionToggle, request: Request, db: AsyncSession = Depends(get_session)):
    def update(sync_db):
        from app.db.models import Permission, Role, RolePermission
        from app.services.domain import audit
        party = _system_super_user(sync_db, request)
        role = sync_db.get(Role, role_id)
        require(role is not None, "Role not found", 404)
        require(role_id != "ROLE-SYSTEM-SUPER-USER", "System super user permissions are immutable", 409)
        require(sync_db.get(Permission, permission_code) is not None, "Permission not found", 404)
        require(permission_code != "platform.admin" or role.scope == "PLATFORM", "Platform administration cannot be granted to an organisation role", 409)
        current = sync_db.get(RolePermission, {"role_id": role_id, "permission_code": permission_code})
        if payload.enabled and current is None:
            sync_db.add(RolePermission(role_id=role_id, permission_code=permission_code))
        if not payload.enabled and current is not None:
            sync_db.delete(current)
        audit(sync_db, party, "ROLE_PERMISSION_CHANGED", "ROLE", role_id, f"{permission_code}={'allowed' if payload.enabled else 'denied'}")
        return {"ok": True, "roleId": role_id, "permission": permission_code, "enabled": payload.enabled, "updatedBy": party.id}
    result = await db.run_sync(update)
    await db.commit()
    return result


@router.put("/api/v1/admin/rbac/users/{user_id}/permissions/{permission_code:path}", tags=["admin"])
async def set_user_permission(user_id: str, permission_code: str, payload: PermissionToggle, request: Request, db: AsyncSession = Depends(get_session)):
    def update(sync_db):
        from app.db.models import OrganisationMembership, Permission, User, UserPermissionOverride
        from app.core.security import new_id, now
        from app.services.domain import audit
        party = _system_super_user(sync_db, request)
        user = sync_db.get(User, user_id)
        require(user is not None, "User not found", 404)
        require(user.data.get("role") != "system_super_user", "System super user permissions are immutable", 409)
        require(sync_db.get(Permission, permission_code) is not None, "Permission not found", 404)
        require(permission_code != "platform.admin" or user.data.get("role") == "ADMIN", "Platform administration cannot be granted to this user", 409)
        organisation_id = payload.organisationId or sync_db.info.get("active_organisation_id")
        if user.data.get("role") not in {"ADMIN", "system_super_user"}:
            if organisation_id is None:
                membership = sync_db.scalar(select(OrganisationMembership).where(
                    OrganisationMembership.user_id == user_id,
                    OrganisationMembership.status == "ACTIVE",
                ).order_by(OrganisationMembership.is_primary.desc()).limit(1))
                organisation_id = membership.organisation_id if membership else None
            require(
                organisation_id is not None and sync_db.scalar(select(OrganisationMembership.id).where(
                    OrganisationMembership.user_id == user_id,
                    OrganisationMembership.organisation_id == organisation_id,
                    OrganisationMembership.status == "ACTIVE",
                )) is not None,
                "User is not an active member of this organisation",
                409,
            )
        query = select(UserPermissionOverride).where(
            UserPermissionOverride.user_id == user_id,
            UserPermissionOverride.permission_code == permission_code,
            UserPermissionOverride.organisation_id.is_(None)
            if organisation_id is None
            else UserPermissionOverride.organisation_id == organisation_id,
        )
        override = sync_db.scalar(query)
        if override is None:
            override = UserPermissionOverride(
                id=new_id("UPO"), user_id=user_id, organisation_id=organisation_id,
                permission_code=permission_code, enabled=payload.enabled,
                updated_by=party.id, updated_at=now(),
            )
            sync_db.add(override)
        else:
            override.enabled, override.updated_by, override.updated_at = payload.enabled, party.id, now()
        audit(sync_db, party, "USER_PERMISSION_CHANGED", "USER", user_id, f"{permission_code}={'allowed' if payload.enabled else 'denied'} organisation={organisation_id or 'platform'}")
        return {"ok": True, "userId": user_id, "organisationId": organisation_id, "permission": permission_code, "enabled": payload.enabled, "updatedBy": party.id}
    result = await db.run_sync(update)
    await db.commit()
    return result


@router.get("/api/v1/admin/market-matching-config", tags=["admin"])
async def get_market_rules(request: Request, db: AsyncSession = Depends(get_session)):
    await db.run_sync(_system_super_user, request)
    return await db.run_sync(market_matching.rules_for)


@router.put("/api/v1/admin/market-matching-config", tags=["admin"])
async def set_market_rules(payload: market_matching.MarketRules, request: Request, db: AsyncSession = Depends(get_session)):
    from app.core.security import now
    from app.db.models import PlatformSetting
    from app.services.domain import audit

    party = await db.run_sync(_system_super_user, request)
    await db.merge(PlatformSetting(key=market_matching.KEY, value=payload.model_dump(),
                                   updated_at=now(), updated_by=party.id))
    await db.run_sync(audit, party, "MARKET_MATCHING_CONFIGURATION_CHANGED", "PLATFORM_SETTING",
                      market_matching.KEY, "Local transport ranking rules updated")
    await db.commit()
    return payload


@router.get("/api/v1/admin/matching-config", tags=["admin"])
async def get_matching_config(request: Request, db: AsyncSession = Depends(get_session)):
    def read(sync_db):
        from app.services.matching import matching_config
        _system_super_user(sync_db, request)
        return matching_config(sync_db)
    return await db.run_sync(read)


@router.put("/api/v1/admin/matching-config", tags=["admin"])
async def set_matching_config(payload: MatchingConfigInput, request: Request, db: AsyncSession = Depends(get_session)):
    def update(sync_db):
        from app.core.security import now
        from app.db.models import PlatformSetting
        party = _system_super_user(sync_db, request)
        value = payload.model_dump()
        require(set(value["weights"]) == {"proximity", "capacity", "timing", "lane", "rating"}, "Matching weight fields are invalid", 400)
        require(all(0 <= weight <= 100 for weight in value["weights"].values()), "Matching weights must be between 0 and 100", 400)
        require(abs(sum(value["weights"].values()) - 100) < 0.01, "Matching weights must total 100", 400)
        record = sync_db.get(PlatformSetting, "matching")
        if record is None:
            record = PlatformSetting(key="matching", value=value, updated_at=now(), updated_by=party.id)
            sync_db.add(record)
        else:
            record.value = value
            record.updated_at = now()
            record.updated_by = party.id
        sync_db.flush()
        from app.services.domain import refresh_suggestions
        refresh_suggestions(sync_db)
        from app.services.domain import audit
        audit(sync_db, party, "MATCHING_CONFIGURATION_CHANGED", "PLATFORM_SETTING", "matching", "Matching rules and eligibility gates updated")
        return value
    result = await db.run_sync(update)
    await db.commit()
    return result


@router.get("/api/v1/organisations/{organisation_id}/drivers/{driver_id}/documents", tags=["drivers"])
async def driver_documents(
    organisation_id: str,
    driver_id: str,
    request: Request,
    db: AsyncSession = Depends(get_session),
):
    from app.services.driver_compliance import list_documents

    party = await db.run_sync(lambda sync_db: current_party(sync_db, request))
    result = await db.run_sync(
        lambda sync_db: list_documents(sync_db, party, organisation_id, driver_id)
    )
    # Commits the one-time registration-document backfill for older drivers.
    await db.commit()
    return result


@router.post("/api/v1/organisations/{organisation_id}/drivers/{driver_id}/documents", tags=["drivers"])
async def upload_driver_document(
    organisation_id: str,
    driver_id: str,
    request: Request,
    file: UploadFile = File(...),
    document_type: str = Form(...),
    document_number: str = Form(""),
    issued_at: str = Form(""),
    expires_at: str = Form(""),
    db: AsyncSession = Depends(get_session),
):
    from app.services.driver_compliance import create_document

    content = await file.read(settings.max_upload_bytes + 1)

    def create(sync_db):
        party = current_party(sync_db, request)
        from app.services.rbac import enforce_verification_access

        enforce_verification_access(party, "driverDocuments.create", True)
        upload = store(sync_db, party, content, file.filename, "DRIVER_DOCUMENT")
        return create_document(
            sync_db,
            party,
            organisation_id,
            driver_id,
            document_type=document_type,
            document_number=document_number,
            issued_at=issued_at,
            expires_at=expires_at,
            upload=upload,
        )

    result = await db.run_sync(create)
    await db.commit()
    return result


@router.delete("/api/v1/organisations/{organisation_id}/drivers/{driver_id}/documents/{document_id}", tags=["drivers"])
async def delete_driver_document(
    organisation_id: str,
    driver_id: str,
    document_id: str,
    request: Request,
    db: AsyncSession = Depends(get_session),
):
    from app.services.driver_compliance import delete_document

    party = await db.run_sync(lambda sync_db: current_party(sync_db, request))
    result = await db.run_sync(
        lambda sync_db: delete_document(
            sync_db, party, organisation_id, driver_id, document_id
        )
    )
    await db.commit()
    return result


@router.get("/healthz")
async def health():
    return {"status": "ok", "version": BACKEND_VERSION}


@router.get("/api/v1/health")
async def ready(db: AsyncSession = Depends(get_session)):
    await db.execute(text("SELECT 1"))
    return {"status": "ok", "database": "postgresql", "version": BACKEND_VERSION}


@router.post("/api/v1/tracking/trips/{trip_id}/positions", tags=["tracking"])
async def record_vehicle_position(
    trip_id: str,
    payload: PositionInput,
    request: Request,
    db: AsyncSession = Depends(get_session),
):
    from app.services.live_tracking import hub, save_position

    party = await db.run_sync(lambda sync_db: current_party(sync_db, request))
    from app.services.rbac import require_permission

    await db.run_sync(lambda sync_db: require_permission(sync_db, party, "tracking.publish"))
    position = await save_position(db, trip_id, party, payload)
    await db.commit()
    await hub.publish(trip_id, position)
    return position


@router.get("/api/v1/tracking/trips/{trip_id}/positions/latest", tags=["tracking"])
async def latest_vehicle_position(
    trip_id: str,
    request: Request,
    db: AsyncSession = Depends(get_session),
):
    from app.services.live_tracking import latest_position

    party = await db.run_sync(lambda sync_db: current_party(sync_db, request))
    from app.services.rbac import require_permission

    await db.run_sync(lambda sync_db: require_permission(sync_db, party, "tracking.read"))
    return await latest_position(db, trip_id, party)


@router.get("/api/v1/tracking/trips/{trip_id}/positions", tags=["tracking"])
async def vehicle_position_history(
    trip_id: str,
    request: Request,
    limit: int = 100,
    db: AsyncSession = Depends(get_session),
):
    from app.services.live_tracking import position_history

    require(1 <= limit <= 500, "Limit must be between 1 and 500", 400)
    party = await db.run_sync(lambda sync_db: current_party(sync_db, request))
    from app.services.rbac import require_permission

    await db.run_sync(lambda sync_db: require_permission(sync_db, party, "tracking.read"))
    return await position_history(db, trip_id, party, limit)


@router.websocket("/api/v1/tracking/trips/{trip_id}/live")
async def live_vehicle_position(websocket: WebSocket, trip_id: str):
    from app.db.session import AsyncSessionLocal
    from app.services.live_tracking import authorize_view, hub, latest_position, websocket_party

    try:
        origin = websocket.headers.get("origin")
        require(origin in settings.cors_origins, "WebSocket origin is not allowed", 403)
        async with AsyncSessionLocal() as db:
            party = await websocket_party(db, websocket)
            from app.services.rbac import require_permission

            await db.run_sync(lambda sync_db: require_permission(sync_db, party, "tracking.read"))
            await authorize_view(db, trip_id, party)
            latest = await latest_position(db, trip_id, party)
        await websocket.accept()
        await hub.add(trip_id, websocket)
        if latest:
            await websocket.send_json({"type": "position", "position": latest})
        while True:
            # Clients send a small keepalive message; location updates flow from
            # authenticated HTTP ingestion to every connected viewer.
            await websocket.receive_text()
    except (AppError, WebSocketDisconnect):
        if websocket.client_state.name == "CONNECTING":
            await websocket.close(code=4401)
    finally:
        await hub.remove(trip_id, websocket)


@router.websocket("/api/v1/messages/conversations/{conversation_id}/live")
async def live_messages(websocket: WebSocket, conversation_id: str):
    from app.db.session import AsyncSessionLocal
    from app.services.messaging import authorize

    last_seen = ""
    try:
        origin = websocket.headers.get("origin")
        require(origin in settings.cors_origins, "WebSocket origin is not allowed", 403)
        async with AsyncSessionLocal() as db:
            def authorize_socket(sync_db):
                party = current_party(sync_db, websocket)
                from app.services.rbac import require_permission

                require_permission(sync_db, party, "messages.read")
                authorize(sync_db, party, conversation_id)

            await db.run_sync(authorize_socket)
        await websocket.accept()
        while True:
            async with AsyncSessionLocal() as db:
                def read(sync_db):
                    party = current_party(sync_db, websocket)
                    authorize(sync_db, party, conversation_id)
                    from app.services.records import rows

                    return sorted(
                        [
                            row.data
                            for row in rows(sync_db, "messages")
                            if row.data["conversationId"] == conversation_id
                            and row.data["createdAt"] > last_seen
                        ],
                        key=lambda item: item["createdAt"],
                    )

                fresh = await db.run_sync(read)
            for message in fresh:
                await websocket.send_json({"type": "message", "message": message})
                last_seen = message["createdAt"]
            await asyncio.sleep(1)
    except (AppError, WebSocketDisconnect):
        if websocket.client_state.name != "DISCONNECTED":
            await websocket.close(code=4401)


@router.get("/api/v1/capabilities")
async def capabilities():
    return {
        "googleLogin": False,
        "maps": bool(
            (
                settings.geocoding_provider == "tomtom"
                and settings.tomtom_url
                and settings.tomtom_api_key
            )
            or (settings.geocoding_provider == "photon" and settings.photon_url)
        )
        and bool(settings.valhalla_url),
        "geocodingProvider": settings.geocoding_provider,
        "routingProvider": settings.routing_provider,
    }


async def admin_party(db: AsyncSession, request: Request):
    party = await db.run_sync(lambda sync_db: current_party(sync_db, request))
    from app.services.rbac import require_permission

    await db.run_sync(lambda sync_db: require_permission(sync_db, party, "system.logs.read"))
    return party


@router.get("/api/v1/system-logs", tags=["admin"])
async def system_log_index(request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.system_logs import browse

    await admin_party(db, request)
    return browse()


@router.get("/api/v1/system-logs/{group}/{filename}/content", tags=["admin"])
async def system_log_content(
    group: str,
    filename: str,
    request: Request,
    db: AsyncSession = Depends(get_session),
):
    from app.services.system_logs import resolve_log, tail

    await admin_party(db, request)
    return tail(resolve_log(group, filename))


@router.get("/api/v1/system-logs/{group}/{filename}/download", tags=["admin"])
async def download_system_log(
    group: str,
    filename: str,
    request: Request,
    db: AsyncSession = Depends(get_session),
):
    from app.services.system_logs import resolve_log

    await admin_party(db, request)
    path = resolve_log(group, filename)
    return FileResponse(path, media_type="text/plain", filename=filename)


def _execute_sync(sync_db, name, payload, method, request, response):
    procedure = REGISTRY.get(name)
    require(procedure is not None, "Procedure not found", 404)
    require(method == ("POST" if procedure.mutation else "GET"), "Method not allowed", 405)
    data = procedure.schema.model_validate(payload or {})
    party = current_party(sync_db, request, not procedure.public)
    if party is not None:
        from app.services.rbac import enforce_procedure_permission, enforce_verification_access

        if not procedure.public:
            enforce_verification_access(party, name, procedure.mutation, delta=data if name == "snapshot.sync" else None)
        enforce_procedure_permission(sync_db, party, name)
    module = name.split(".", 1)[0]
    module_logger = logging.getLogger(f"tamp.module.{module}")
    actor = party.id if party else "public"
    try:
        result = dispatch(name, data, sync_db, request, response, party)
        module_logger.info("OK procedure=%s method=%s actor=%s", name, method, actor)
        return result
    except Exception:
        module_logger.exception("FAILED procedure=%s method=%s actor=%s", name, method, actor)
        raise


async def execute(name, payload, method, db, request, response):
    result = await db.run_sync(
        lambda sync_db: _execute_sync(
            sync_db,
            name,
            payload,
            method,
            request,
            response,
        )
    )
    if inspect.isawaitable(result):
        result = await result
    await db.commit()
    return result


@router.api_route("/api/trpc/{paths}", methods=["GET", "POST"], include_in_schema=False)
async def trpc(
    paths: str,
    request: Request,
    response: Response,
    db: AsyncSession = Depends(get_session),
):
    names = paths.split(",")
    require(len(names) <= 20, "Batch limit exceeded", 400)
    batch = request.query_params.get("batch") == "1"
    try:
        raw = (
            await request.json()
            if request.method == "POST"
            else json.loads(request.query_params.get("input", "{}"))
        )
    except (ValueError, UnicodeDecodeError):
        raise AppError("Invalid JSON", 400)
    require(isinstance(raw, dict), "Expected a JSON object", 400)

    results = []
    statuses = []
    for index, name in enumerate(names):
        try:
            envelope = raw.get(str(index), {}) if batch else raw
            require(isinstance(envelope, dict), "Invalid input envelope", 400)
            payload = envelope.get("json")
            require(payload is None or isinstance(payload, dict), "Expected object input", 400)
            if payload is not None:
                payload = {key: value for key, value in payload.items() if value is not None}
            result = await execute(
                name,
                payload,
                request.method,
                db,
                request,
                response,
            )
            results.append({"result": {"data": {"json": result}}})
            statuses.append(200)
        except (AppError, ValidationError, IntegrityError) as exc:
            await db.rollback()
            status = (
                exc.status
                if isinstance(exc, AppError)
                else 400
                if isinstance(exc, ValidationError)
                else 409
            )
            message = (
                exc.message
                if isinstance(exc, AppError)
                else validation_message(exc)
                if isinstance(exc, ValidationError)
                else "Conflicting record or state"
            )
            codes = {
                400: (-32600, "BAD_REQUEST"),
                401: (-32001, "UNAUTHORIZED"),
                403: (-32003, "FORBIDDEN"),
                404: (-32004, "NOT_FOUND"),
                405: (-32005, "METHOD_NOT_SUPPORTED"),
                409: (-32009, "CONFLICT"),
                429: (-32029, "TOO_MANY_REQUESTS"),
                503: (-32003, "INTERNAL_SERVER_ERROR"),
            }
            numeric, code = codes.get(status, (-32603, "INTERNAL_SERVER_ERROR"))
            results.append(
                {
                    "error": {
                        "json": {
                            "message": message,
                            "code": numeric,
                            "data": {
                                "code": code,
                                "httpStatus": status,
                                "path": name,
                            },
                        }
                    }
                }
            )
            statuses.append(status)
        except Exception:
            await db.rollback()
            logger.exception("Procedure failed: %s", name)
            results.append(
                {
                    "error": {
                        "json": {
                            "message": "Internal server error",
                            "code": -32603,
                            "data": {
                                "code": "INTERNAL_SERVER_ERROR",
                                "httpStatus": 500,
                                "path": name,
                            },
                        }
                    }
                }
            )
            statuses.append(500)

    response.status_code = statuses[0] if len(set(statuses)) == 1 else 207
    return results if batch else results[0]


def make_endpoint(name, procedure):
    if procedure.mutation:

        async def endpoint(
            request: Request,
            response: Response,
            payload: procedure.schema,
            db: AsyncSession = Depends(get_session),
        ):
            return await execute(
                name,
                payload.model_dump(mode="json", by_alias=True, exclude_none=True),
                "POST",
                db,
                request,
                response,
            )

    else:

        async def endpoint(
            request: Request,
            response: Response,
            input: str = "{}",
            db: AsyncSession = Depends(get_session),
        ):
            try:
                payload = json.loads(input)
            except ValueError:
                raise AppError("Invalid JSON input", 400)
            return await execute(name, payload, "GET", db, request, response)

    endpoint.__name__ = name.replace(".", "_")
    return endpoint


for procedure_name, registered_procedure in REGISTRY.items():
    router.add_api_route(
        "/api/v1/" + procedure_name.replace(".", "/"),
        make_endpoint(procedure_name, registered_procedure),
        methods=["POST" if registered_procedure.mutation else "GET"],
        tags=[procedure_name.split(".")[0]],
    )


@router.post("/api/uploads")
async def upload(
    request: Request,
    file: UploadFile = File(...),
    kind: str = Form(...),
    db: AsyncSession = Depends(get_session),
):
    content = await file.read(settings.max_upload_bytes + 1)

    def store_upload(sync_db):
        party = current_party(sync_db, request)
        from app.services.rbac import enforce_verification_access

        if kind not in {"AVATAR", "KYC"}:
            enforce_verification_access(party, "uploads.create", True, upload_kind=kind)
        return store(sync_db, party, content, file.filename, kind)

    result = await db.run_sync(store_upload)
    await db.commit()
    return result


@router.get("/api/uploads/{ident}")
async def download(
    ident: str,
    request: Request,
    db: AsyncSession = Depends(get_session),
):
    def authorize_download(sync_db):
        party = current_party(sync_db, request)
        record = needed(sync_db, "uploads", ident)
        allowed = record.owner_id == party.id or is_admin(party)
        if not allowed and record.data["kind"] in {"PASSENGER_PHOTO", "PASSENGER_DOCUMENT"}:
            from app.controllers.passenger import can_read_file

            allowed = can_read_file(sync_db, party, record.data["url"], record.data["kind"])
        if not allowed and record.data["kind"] == "DRIVER_DOCUMENT":
            from app.db.models import MODELS, OrganisationMembership
            from app.services.rbac import permission_codes
            from sqlalchemy import select

            document = sync_db.scalar(
                select(MODELS["driverDocuments"]).where(
                    MODELS["driverDocuments"].data["fileUrl"].as_string() == record.data["url"]
                )
            )
            allowed = bool(
                document
                and "organisations.members.manage"
                in permission_codes(sync_db, party, document.organisation_id)
                and sync_db.scalar(
                    select(OrganisationMembership.id).where(
                        OrganisationMembership.organisation_id == document.organisation_id,
                        OrganisationMembership.user_id == party.id,
                        OrganisationMembership.status == "ACTIVE",
                    )
                )
            )
        if not allowed and record.data["kind"] not in {"KYC", "DRIVER_DOCUMENT", "ASSET_HANDOVER_PHOTO", "PASSENGER_PHOTO", "PASSENGER_DOCUMENT"}:
            from app.services.domain import snapshot

            visible = snapshot(sync_db, party)
            url = record.data["url"]
            allowed = (
                any(item.get("avatarUrl") == url for item in visible["parties"])
                or any(url in truck.get("photos", []) for truck in visible["trucks"])
                or any(proof.get("photoUrl") == url for proof in visible["proofs"])
                or any(
                    message.data.get("attachmentUrl") == url
                    and any(
                        conversation.data["id"] == message.data["conversationId"]
                        and party.id
                        in {
                            conversation.data["ownerId"],
                            conversation.data["carrierId"],
                            conversation.data.get("driverId"),
                        }
                        for conversation in rows(sync_db, "conversations")
                    )
                    for message in rows(sync_db, "messages")
                )
            )
        if not allowed and record.data["kind"] == "ASSET_PHOTO":
            from app.services.rbac import has_permission

            org = sync_db.info.get("active_organisation_id")
            if org and has_permission(sync_db, party, "loads.read"):
                allowed = any(
                    record.data["url"] in asset.data["photos"]
                    and (asset.organisation_id == org or asset.data["published"])
                    for asset in rows(sync_db, "hireAssets")
                )
        if not allowed and record.data["kind"] == "ASSET_HANDOVER_PHOTO":
            from app.services.rbac import has_permission
            from app.db.models import MODELS
            from sqlalchemy import or_, select

            org = sync_db.info.get("active_organisation_id")
            if org and has_permission(sync_db, party, "loads.read"):
                bookings = MODELS["assetBookings"]
                allowed = any(
                    record.data["url"] in report["photos"]
                    for booking in sync_db.scalars(select(bookings).where(
                        or_(bookings.organisation_id == org, bookings.supplier_id == org)
                    ))
                    for reports in booking.data.get("handovers", {}).values()
                    for report in reports.values()
                )
        require(allowed, "Private file")
        return record.id, dict(record.data)

    record_id, data = await db.run_sync(authorize_download)
    path = Path(settings.upload_path) / record_id
    require(path.is_file(), "File not found", 404)
    return FileResponse(
        path,
        media_type=data["contentType"],
        filename=data["filename"],
        content_disposition_type=(
            "attachment"
            if request.query_params.get("download") == "1"
            else "inline"
        ),
    )

class ReturnLoadPreferences(BaseModel):
    model_config = {"extra": "forbid"}
    enabled: bool = True
    radiusKm: float = Field(default=100, ge=1, le=1000)
    turnaroundMinutes: int = Field(default=60, ge=0, le=1440)
    preferredDestination: dict | None = None


@router.get("/api/v1/return-loads", tags=["matching"])
async def return_load_recommendations(request: Request, db: AsyncSession = Depends(get_session)):
    def read(sync_db):
        from app.services.rbac import require_permission
        from app.services.return_loads import list_recommendations
        party = current_party(sync_db, request)
        require_permission(sync_db, party, "trucks.read")
        require_permission(sync_db, party, "matches.read")
        return list_recommendations(sync_db, party)
    initial = await db.run_sync(read)
    if not settings.return_load_road_routing_enabled:
        return initial
    await db.rollback()  # No read transaction held across provider I/O.
    from app.services.return_routing import refresh_routes
    await refresh_routes([(item["projection"]["location"], item["origin"]) for item in initial["items"]])
    return await db.run_sync(read)


@router.put("/api/v1/return-loads/{truck_id}/preferences", tags=["matching"])
async def update_return_preferences(truck_id: str, payload: ReturnLoadPreferences, request: Request, db: AsyncSession = Depends(get_session)):
    def update(sync_db):
        from app.services.rbac import require_permission
        from app.db.models import PlatformSetting
        from app.core.security import now
        from app.services.domain import audit
        party = current_party(sync_db, request)
        require_permission(sync_db, party, "trucks.manage")
        truck = needed(sync_db, "trucks", truck_id, True)
        require(truck.organisation_id == sync_db.info.get("active_organisation_id"), "Truck belongs to another organisation", 403)
        value = payload.model_dump()
        place = value.get("preferredDestination")
        if place:
            require(isinstance(place.get("lat"), (float, int)) and -90 <= place["lat"] <= 90 and isinstance(place.get("lng"), (float, int)) and -180 <= place["lng"] <= 180 and isinstance(place.get("label"), str) and 0 < len(place["label"]) <= 500, "Select a valid preferred destination", 400)
            value["preferredDestination"] = {key: place[key] for key in ("lat", "lng", "label", "province") if key in place}
        key = f"return-load:{truck_id}"
        record = sync_db.get(PlatformSetting, key)
        if record:
            record.value, record.updated_at, record.updated_by = value, now(), party.id
        else:
            sync_db.add(PlatformSetting(key=key, value=value, updated_at=now(), updated_by=party.id))
        audit(sync_db, party, "RETURN_LOAD_PREFERENCES_UPDATED", "TRUCK", truck_id, "Return-load preferences updated")
        return {"ok": True}
    result = await db.run_sync(update)
    await db.commit()
    return result

class ReturnReservationInput(BaseModel):
    model_config = {"extra": "forbid"}
    truckId: str = Field(min_length=1, max_length=80)
    loadId: str = Field(min_length=1, max_length=80)
    parentTripId: str = Field(min_length=1, max_length=80)
    reviewHash: str = Field(pattern=r"^[a-f0-9]{64}$")
    agreed: bool


class ReturnReservationResponse(BaseModel):
    model_config = {"extra": "forbid"}
    action: Literal["approve", "cancel"]
    termsHash: str = Field(pattern=r"^[a-f0-9]{64}$")
    agreed: bool = False
    reason: str | None = Field(default=None, max_length=1000)


def return_reservation_actor(db, request, *, write=False):
    from app.services.rbac import require_permission
    party = current_party(db, request)
    require(party.data.get("role") != "DRIVER", "Return-load reservations are managed by the freight owner and transporter teams", 403)
    require_permission(db, party, "matches.manage" if write else "matches.read")
    require(db.info.get("active_organisation_id"), "Choose an organisation first", 403)
    if write:
        require(party.data.get("verification") == "VERIFIED", "Account verification is required", 403)
    return party


@router.get("/api/v1/return-loads/reservations", tags=["matching"])
async def list_return_reservations(request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.return_reservations import listing
    return await db.run_sync(lambda sync: listing(sync, return_reservation_actor(sync, request)))


@router.post("/api/v1/return-loads/reservations", tags=["matching"])
async def request_return_reservation(payload: ReturnReservationInput, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.return_reservations import propose
    result = await db.run_sync(lambda sync: propose(sync, return_reservation_actor(sync, request, write=True), payload, request))
    await db.commit()
    return result


@router.post("/api/v1/return-loads/reservations/{reservation_id}/respond", tags=["matching"])
async def respond_return_reservation(reservation_id: str, payload: ReturnReservationResponse, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.return_reservations import respond
    result = await db.run_sync(lambda sync: respond(sync, return_reservation_actor(sync, request, write=True), reservation_id, payload, request))
    await db.commit()
    return result


@router.get('/api/v1/shared-loads', tags=['matching'])
async def shared_load_recommendations(request: Request, max_extra_km: float = 30, max_extra_minutes: int = 60, db: AsyncSession = Depends(get_session)):
    from app.core.errors import require
    require(0 <= max_extra_km <= 150 and 0 <= max_extra_minutes <= 240, 'Choose detour limits within 150 km and 240 minutes', 422)
    def read(sync_db):
        from app.services.rbac import require_permission
        from app.services.shared_loads import list_recommendations
        party = current_party(sync_db, request)
        require_permission(sync_db, party, 'trucks.read')
        require_permission(sync_db, party, 'matches.read')
        return list_recommendations(sync_db, party, max_extra_km, max_extra_minutes)
    return await db.run_sync(read)


class SharedPlanInput(BaseModel):
    model_config = {'extra':'forbid'}
    recommendationId: str = Field(min_length=1,max_length=250)
    reviewHash: str = Field(pattern=r'^[a-f0-9]{64}$')
    maxExtraKm: float = Field(default=30,ge=0,le=150,allow_inf_nan=False)
    maxExtraMinutes: int = Field(default=60,ge=0,le=240)


class SharedRoadReviewInput(SharedPlanInput):
    routeTokens: list[Annotated[str, Field(min_length=1,max_length=500000)]] = Field(min_length=4,max_length=4)
    directRouteTokens: list[Annotated[str, Field(min_length=1,max_length=500000)]] = Field(min_length=2,max_length=2)


class SharedProposalInput(SharedPlanInput):
    validationToken: str = Field(min_length=1,max_length=4000000)
    rates: dict[str,float] = Field(min_length=2,max_length=2)
    agreed: bool


class SharedResponseInput(BaseModel):
    model_config = {'extra':'forbid'}
    action: Literal['approve','reject','cancel']
    termsHash: str = Field(pattern=r'^[a-f0-9]{64}$')
    agreed: bool = False
    reason: str | None = Field(default=None,max_length=1000)


@router.post('/api/v1/shared-loads/validate', tags=['matching'])
async def shared_road_review(payload: SharedRoadReviewInput, request: Request, db: AsyncSession = Depends(get_session)):
    # Read-only proof: no agreement, hold or notification is created.
    from app.services.shared_road_plan import validate
    return await db.run_sync(lambda sync: validate(sync, return_reservation_actor(sync,request,write=True), payload))


@router.get('/api/v1/shared-loads/agreements', tags=['matching'])
async def shared_agreements_list(request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.shared_agreements import listing
    return await db.run_sync(lambda sync: listing(sync,return_reservation_actor(sync,request)))


@router.post('/api/v1/shared-loads/agreements', tags=['matching'])
async def shared_agreements_propose(payload: SharedProposalInput, request: Request, db: AsyncSession = Depends(get_session)):
    from math import isfinite
    from app.services.shared_agreements import propose
    require(payload.agreed and all(isfinite(value) and 0<value<=100000000 and round(value,2)==value for value in payload.rates.values()),'Confirm the plan and enter positive shipment prices',422)
    result=await db.run_sync(lambda sync: propose(sync,return_reservation_actor(sync,request,write=True),payload))
    await db.commit()
    return result


@router.post('/api/v1/shared-loads/agreements/{agreement_id}/respond', tags=['matching'])
async def shared_agreements_respond(agreement_id: str,payload: SharedResponseInput,request: Request,db: AsyncSession=Depends(get_session)):
    from app.services.shared_agreements import respond
    result=await db.run_sync(lambda sync: respond(sync,return_reservation_actor(sync,request,write=True),agreement_id,payload))
    await db.commit()
    return result


class SharedActivationInput(BaseModel):
    model_config={'extra':'forbid'}
    termsHash: str = Field(pattern=r'^[a-f0-9]{64}$')
    routeTokens: list[str] = Field(min_length=4,max_length=4)

class SharedDriverInput(BaseModel):
    model_config={'extra':'forbid'}
    driverId: str = Field(min_length=1,max_length=80)

class SharedJourneyAction(BaseModel):
    model_config={'extra':'forbid'}
    action: Literal['ACCEPT','DECLINE','START','COMPLETE_STOP','POSITION']
    revision: int = Field(ge=0)
    reason: str | None = Field(default=None,max_length=1000)
    recipientName: str | None = Field(default=None,max_length=160)
    lat: float | None = Field(default=None,ge=-90,le=90,allow_inf_nan=False)
    lng: float | None = Field(default=None,ge=-180,le=180,allow_inf_nan=False)
    accuracyM: float | None = Field(default=None,ge=0,le=100,allow_inf_nan=False)


def shared_journey_actor(db,request,*,manage=False,driver=False):
    from app.services.rbac import require_permission
    from app.api.deps import is_admin
    party=current_party(db,request)
    require(is_admin(party) or db.info.get('active_organisation_id'),'Choose an organisation first',403)
    permission='dispatch.manage' if manage else 'dispatch.respond' if driver or party.data['role']=='DRIVER' else 'matches.read'
    require_permission(db,party,permission)
    if manage or driver: require(party.data.get('verification')=='VERIFIED','Account verification is required',403)
    return party

@router.get('/api/v1/shared-journeys',tags=['dispatch'])
async def shared_journeys_list(request: Request,db: AsyncSession=Depends(get_session)):
    from app.services.shared_journeys import listing
    return await db.run_sync(lambda sync:listing(sync,shared_journey_actor(sync,request)))

@router.post('/api/v1/shared-loads/agreements/{agreement_id}/activate',tags=['dispatch'])
async def shared_journey_activate(agreement_id:str,payload:SharedActivationInput,request:Request,db:AsyncSession=Depends(get_session)):
    from app.services.shared_journeys import activate
    result=await db.run_sync(lambda sync:activate(sync,shared_journey_actor(sync,request,manage=True),agreement_id,payload))
    await db.commit();return result

@router.post('/api/v1/shared-journeys/{journey_id}/assign',tags=['dispatch'])
async def shared_journey_assign(journey_id:str,payload:SharedDriverInput,request:Request,db:AsyncSession=Depends(get_session)):
    from app.services.shared_journeys import assign
    result=await db.run_sync(lambda sync:assign(sync,shared_journey_actor(sync,request,manage=True),journey_id,payload))
    await db.commit();return result

@router.post('/api/v1/shared-journeys/{journey_id}/action',tags=['dispatch'])
async def shared_journey_action(journey_id:str,payload:SharedJourneyAction,request:Request,db:AsyncSession=Depends(get_session)):
    from app.services.shared_journeys import act
    result=await db.run_sync(lambda sync:act(sync,shared_journey_actor(sync,request,driver=True),journey_id,payload))
    await db.commit();return result


class SharedFinanceAction(BaseModel):
    model_config = {'extra': 'forbid'}
    action: Literal['RECORD_PAYMENT', 'RELEASE_PAYOUT', 'VOID', 'HOLD', 'RELEASE_HOLD']
    reference: str = Field(min_length=3, max_length=120)
    note: str | None = Field(default=None, max_length=2000)
    requestId: str = Field(pattern=r'^[a-zA-Z0-9-]{16,80}$')


def shared_finance_actor(db, request, *, write=False):
    from app.services.rbac import require_permission
    from app.api.deps import is_admin
    party = current_party(db, request)
    require_permission(db, party, 'finance.manage' if write else 'finance.read')
    require(party.data['role'] != 'DRIVER', 'Finance access is not available for this role', 403)
    if write:
        require(is_admin(party) and party.data.get('verification') == 'VERIFIED', 'Verified platform finance administrator required', 403)
    return party


@router.get('/api/v1/shared-finance', tags=['finance'])
async def shared_invoices_list(request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.shared_finance import listing
    return await db.run_sync(lambda sync: listing(sync, shared_finance_actor(sync, request)))


@router.post('/api/v1/shared-finance/reconcile', tags=['finance'])
async def shared_invoices_reconcile(request: Request, db: AsyncSession = Depends(get_session)):
    from sqlalchemy import select
    from app.db.models import SharedJourney, SharedInvoice
    from app.services.domain import lock_domain, audit
    from app.services.shared_finance import issue
    def reconcile(sync):
        party = shared_finance_actor(sync, request, write=True)
        lock_domain(sync)
        created = 0
        for journey in sync.scalars(select(SharedJourney)):
            for allocation in journey.data['allocations']:
                if allocation['status'] != 'DELIVERED':
                    continue
                existing = sync.scalar(select(SharedInvoice.id).where(SharedInvoice.journey_id == journey.id, SharedInvoice.load_id == allocation['loadId']))
                if not existing:
                    issue(sync, journey, allocation['loadId']); created += 1
        audit(sync, party, 'SHARED_INVOICES_RECONCILED', 'SYSTEM', 'shared-finance', f'{created} delivered shipment invoices created')
        return {'created': created}
    result = await db.run_sync(reconcile)
    await db.commit()
    return result


@router.post('/api/v1/shared-finance/{invoice_id}/action', tags=['finance'])
async def shared_invoice_action(invoice_id: str, payload: SharedFinanceAction, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.shared_finance import action
    result = await db.run_sync(lambda sync: action(sync, shared_finance_actor(sync, request, write=True), invoice_id, payload))
    await db.commit()
    return result


class SharedExceptionCommand(BaseModel):
    model_config = {'extra': 'forbid'}
    action: Literal['CANCEL_SHIPMENT', 'CANCEL_JOURNEY', 'REPORT', 'RESOLVE', 'VALIDATE_ROUTE']
    revision: int = Field(ge=0)
    requestId: str = Field(pattern=r'^[a-zA-Z0-9-]{16,80}$')
    reason: str = Field(min_length=3, max_length=1000)
    loadId: str | None = Field(default=None, max_length=80)
    exceptionId: str | None = Field(default=None, max_length=80)
    kind: Literal['DELAY', 'BREAKDOWN', 'FAILED_DELIVERY', 'OTHER'] | None = None
    repost: bool = False
    routeTokens: list[str] = Field(default_factory=list, max_length=4)


@router.post('/api/v1/shared-journeys/{journey_id}/exceptions', tags=['dispatch'])
async def shared_exception_command(journey_id: str, payload: SharedExceptionCommand, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.shared_exceptions import command
    result = await db.run_sync(lambda sync: command(sync, current_party(sync, request), journey_id, payload))
    await db.commit()
    return result


class SharedRatingInput(BaseModel):
    model_config = {'extra': 'forbid'}
    loadId: str = Field(min_length=1, max_length=80)
    companyStars: int = Field(ge=1, le=5, strict=True)
    driverStars: int = Field(ge=1, le=5, strict=True)
    comment: str = Field(default='', max_length=1000)


@router.post('/api/v1/shared-journeys/{journey_id}/rating', tags=['dispatch'])
async def shared_delivery_rating(journey_id: str, payload: SharedRatingInput, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.shared_operations import rate
    result = await db.run_sync(lambda sync: rate(sync, current_party(sync, request), journey_id, payload))
    await db.commit()
    return result


# Private ongoing freight requirements. These do not mutate operational loads.
@router.get('/api/v1/freight-contracts', tags=['contracts'])
async def list_freight_contracts(request: Request, q: str = Query(default='', max_length=160),
        status: Literal['DRAFT', 'PUBLISHED', 'PAUSED', 'ARCHIVED'] | None = None, offset: int = Query(default=0, ge=0),
        limit: int = Query(default=25, ge=1, le=100), db: AsyncSession = Depends(get_session)):
    from app.services.freight_contracts import listing
    return await db.run_sync(lambda sync: listing(sync, current_party(sync, request), q.strip(), status, offset, limit))


@router.get('/api/v1/freight-contracts/{contract_id}', tags=['contracts'])
async def get_freight_contract(contract_id: str, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.freight_contracts import scoped, render
    return await db.run_sync(lambda sync: render(sync, scoped(sync, current_party(sync, request), contract_id)))


@router.post('/api/v1/freight-contracts', tags=['contracts'])
async def create_freight_contract(payload: ContractCreate, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.freight_contracts import create
    result = await db.run_sync(lambda sync: create(sync, current_party(sync, request), payload))
    await db.commit()
    return result


@router.put('/api/v1/freight-contracts/{contract_id}', tags=['contracts'])
async def update_freight_contract(contract_id: str, payload: ContractUpdate, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.freight_contracts import update
    result = await db.run_sync(lambda sync: update(sync, current_party(sync, request), contract_id, payload))
    await db.commit()
    return result


@router.post('/api/v1/freight-contracts/{contract_id}/archive', tags=['contracts'])
async def archive_freight_contract(contract_id: str, payload: ContractArchive, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.freight_contracts import update
    result = await db.run_sync(lambda sync: update(sync, current_party(sync, request), contract_id, payload, archive=True))
    await db.commit()
    return result


@router.post('/api/v1/freight-contracts/{contract_id}/recommendations', tags=['contracts'])
async def contract_recommendations(contract_id: str, request: Request,
        payload: ContractMatching, db: AsyncSession = Depends(get_session)):
    from app.services.freight_contracts import recommendations
    return await db.run_sync(lambda sync: recommendations(sync, current_party(sync, request), contract_id, payload))


@router.post('/api/v1/freight-contracts/{contract_id}/publish', tags=['contracts'])
async def publish_freight_contract(contract_id: str, payload: ContractPublish, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.freight_contracts import publish
    result = await db.run_sync(lambda sync: publish(sync, current_party(sync, request), contract_id, payload))
    await db.commit()
    return result


@router.post('/api/v1/freight-contracts/{contract_id}/pause', tags=['contracts'])
async def pause_freight_contract(contract_id: str, payload: ContractArchive, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.freight_contracts import pause
    result = await db.run_sync(lambda sync: pause(sync, current_party(sync, request), contract_id, payload))
    await db.commit()
    return result


@router.get('/api/v1/freight-contracts/{contract_id}/operations', tags=['contracts'])
async def freight_contract_operations(contract_id: str, request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.freight_contracts import operations
    return await db.run_sync(lambda sync: operations(sync, current_party(sync, request), contract_id))


@router.get("/api/v1/return-loads/upcoming-driver-jobs", tags=["dispatch"])
async def upcoming_driver_return_jobs(request: Request, db: AsyncSession = Depends(get_session)):
    from app.services.return_reservations import driver_upcoming
    def read(sync):
        party = current_party(sync, request)
        require(party.data.get("role") == "DRIVER", "Driver access required", 403)
        return driver_upcoming(sync, party)
    return await db.run_sync(read)
