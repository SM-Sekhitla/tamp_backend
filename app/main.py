import asyncio
import logging
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api.v1.router import router
from app.core.config import settings
from app.core.errors import AppError, validation_message
from app.core.logging import configure_file_logging
from app.db.session import engine
from app.middleware.body_limit import BodyLimitMiddleware
from app.middleware.csrf import CsrfMiddleware
from app.middleware.rate_limit import RateLimitMiddleware
from app.middleware.request_context import RequestContextMiddleware
from app.middleware.security import SecurityHeadersMiddleware


@asynccontextmanager
async def lifespan(app: FastAPI):
    from app.db.session import AsyncSessionLocal
    from app.services.initial_users import ensure_platform_super_user
    from app.services.rbac import repair_legacy_user_access, seed_rbac

    async with AsyncSessionLocal.begin() as db:
        await db.run_sync(seed_rbac)
        await db.run_sync(repair_legacy_user_access)

    await ensure_platform_super_user()
    async def recurring_worker():
        while True:
            try:
                async with AsyncSessionLocal.begin() as db:
                    await db.run_sync(
                        lambda sync_db: __import__(
                            "app.services.recurring_loads", fromlist=["materialize_recurring_loads"]
                        ).materialize_recurring_loads(sync_db)
                    )
                    await db.run_sync(
                        lambda sync_db: __import__(
                            "app.services.freight_contracts", fromlist=["materialize_contract_loads"]
                        ).materialize_contract_loads(sync_db)
                    )
            except Exception:
                logging.getLogger("tamp.recurring_loads").exception("Recurring load worker failed")
            await asyncio.sleep(60)

    async def compliance_notification_worker():
        while True:
            try:
                async with AsyncSessionLocal.begin() as db:
                    await db.run_sync(
                        lambda sync_db: __import__(
                            "app.services.notifications",
                            fromlist=["create_compliance_expiry_notifications"],
                        ).create_compliance_expiry_notifications(sync_db)
                    )
            except Exception:
                logging.getLogger("tamp.notifications").exception(
                    "Compliance notification worker failed"
                )
            await asyncio.sleep(3600)

    async def engagement_expiry_worker():
        from app.services.return_reservations import reconcile
        from app.services.return_routing import refresh_reserved_routes
        while True:
            try:
                await refresh_reserved_routes()
                async with AsyncSessionLocal.begin() as db:
                    await db.run_sync(
                        lambda sync_db: __import__(
                            "app.services.engagements",
                            fromlist=["expire_stale_engagements"],
                        ).expire_stale_engagements(sync_db)
                    )
                    await db.run_sync(reconcile)
                    from app.services.notifications import create_return_match_notifications
                    await db.run_sync(create_return_match_notifications)
            except Exception:
                logging.getLogger("tamp.engagements").exception(
                    "Engagement expiry worker failed"
                )
            await asyncio.sleep(60)

    async def charter_eta_worker():
        from app.services.charter_eta import refresh_charter_etas

        while True:
            try:
                await refresh_charter_etas()
            except Exception:
                logging.getLogger("tamp.charter_eta").exception("Charter ETA worker failed")
            await asyncio.sleep(15)

    charter_eta_task = asyncio.create_task(charter_eta_worker()) if settings.valhalla_url and settings.routing_provider == "valhalla" else None
    recurring_task = asyncio.create_task(recurring_worker())
    compliance_notification_task = asyncio.create_task(compliance_notification_worker())
    engagement_expiry_task = asyncio.create_task(engagement_expiry_worker())
    try:
        yield
    finally:
        recurring_task.cancel()
        compliance_notification_task.cancel()
        engagement_expiry_task.cancel()
        with suppress(asyncio.CancelledError):
            await recurring_task
        with suppress(asyncio.CancelledError):
            await compliance_notification_task
        with suppress(asyncio.CancelledError):
            await engagement_expiry_task
        if charter_eta_task:
            charter_eta_task.cancel()
            with suppress(asyncio.CancelledError):
                await charter_eta_task
        from app.services.maps import close_provider_client

        await close_provider_client()
        await engine.dispose()


def create_app():
    logging.basicConfig(level=logging.INFO)
    configure_file_logging()
    app = FastAPI(
        title=settings.app_name,
        version="1.0.0",
        docs_url="/docs" if settings.environment != "production" else None,
        lifespan=lifespan,
    )
    app.include_router(router)
    app.add_middleware(BodyLimitMiddleware)
    app.add_middleware(RateLimitMiddleware)
    app.add_middleware(CsrfMiddleware)
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
        allow_headers=["Content-Type", "X-TAMP-Request"],
    )
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.allowed_hosts)

    @app.exception_handler(AppError)
    async def error(request: Request, exc: AppError):
        return JSONResponse({"error": exc.message}, status_code=exc.status)

    @app.exception_handler(IntegrityError)
    async def conflict(request: Request, exc):
        return JSONResponse({"error": "Conflicting record or state"}, status_code=409)

    @app.exception_handler(ValidationError)
    @app.exception_handler(RequestValidationError)
    async def invalid(request: Request, exc):
        return JSONResponse({"error": validation_message(exc)}, status_code=400)

    @app.exception_handler(Exception)
    async def internal(request: Request, exc):
        logging.getLogger("tamp").error("Unhandled request failure", exc_info=exc)
        return JSONResponse({"error": "Internal server error"}, status_code=500)

    return app


app = create_app()
