"""Opt-in, bounded async road enrichment. No network calls unless explicitly enabled."""

import asyncio
import hashlib
import json
import math
from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.core.config import settings
from app.core.errors import AppError
from app.core.security import now
from app.db.models import MODELS, PlatformSetting, ReturnLoadReservation
from app.db.session import AsyncSessionLocal
from app.schemas.domain import RouteInput
from app.services.matching import distance, dt


def route_key(origin, destination):
    points = [[p["lat"], p["lng"]] for p in (origin, destination)]
    return (
        "return-route:"
        + hashlib.sha256(
            json.dumps(
                [settings.routing_provider, settings.valhalla_url, points], sort_keys=True
            ).encode()
        ).hexdigest()
    )


def fallback(origin, destination):
    km = distance(origin, destination)
    return {
        "distanceKm": km,
        "durationMin": math.ceil(km / 50 * 60),
        "provider": "estimated",
        "checkedAt": now().isoformat(),
        "trafficAware": False,
    }


def cached_route(db, origin, destination):
    if settings.return_load_road_routing_enabled:
        row = db.get(PlatformSetting, route_key(origin, destination))
        if row and dt(row.value["expiresAt"]) > now():
            return row.value
    return fallback(origin, destination)


async def refresh_routes(pairs):
    if not settings.return_load_road_routing_enabled:
        return
    from app.services.maps import route

    unique = {route_key(a, b): (a, b) for a, b in pairs}
    if not unique:
        return
    async with AsyncSessionLocal() as db:
        rows = (
            await db.scalars(select(PlatformSetting).where(PlatformSetting.key.in_(unique)))
        ).all()
        fresh = {r.key for r in rows if dt(r.value["expiresAt"]) > now()}
    semaphore = asyncio.Semaphore(3)

    async def fetch(key, pair):
        a, b = pair
        async with semaphore:
            value = fallback(a, b)
            try:
                result = await asyncio.wait_for(
                    route(
                        RouteInput(
                            origin={k: a[k] for k in ("lat", "lng")},
                            destination={k: b[k] for k in ("lat", "lng")},
                        )
                    ),
                    timeout=2.5,
                )
                km, minutes = float(result["distanceKm"]), float(result["durationMin"])
                if (
                    result.get("provider") != "estimated"
                    and math.isfinite(km)
                    and math.isfinite(minutes)
                    and km >= 0
                    and minutes >= 0
                ):
                    value = {
                        **value,
                        "distanceKm": km,
                        "durationMin": math.ceil(minutes),
                        "provider": result["provider"],
                    }
            except (AppError, TimeoutError, ValueError, KeyError, TypeError, AttributeError):
                pass
            value["expiresAt"] = (
                now() + timedelta(seconds=300 if value["provider"] != "estimated" else 60)
            ).isoformat()
            return key, value

    pending = dict(list((key, pair) for key, pair in unique.items() if key not in fresh)[:12])
    tasks = [asyncio.create_task(fetch(key, pair)) for key, pair in pending.items()]
    if not tasks:
        return
    done, waiting = await asyncio.wait(tasks, timeout=3)
    for task in waiting:
        task.cancel()
    await asyncio.gather(*waiting, return_exceptions=True)
    values = [task.result() for task in done]
    async with AsyncSessionLocal.begin() as db:
        for key, value in values:
            stmt = insert(PlatformSetting).values(
                key=key, value=value, updated_at=now(), updated_by=None
            )
            await db.execute(
                stmt.on_conflict_do_update(
                    index_elements=[PlatformSetting.key], set_={"value": value, "updated_at": now()}
                )
            )


async def refresh_reserved_routes():
    if not settings.return_load_road_routing_enabled:
        return
    async with AsyncSessionLocal() as db:
        rows = (
            await db.scalars(
                select(ReturnLoadReservation)
                .where(ReturnLoadReservation.status.in_({"REQUESTED", "RESERVED"}))
                .order_by(ReturnLoadReservation.created_at)
                .limit(100)
            )
        ).all()
        pairs = []
        for row in rows:
            trip = await db.get(MODELS["trips"], row.parent_trip_id)
            match = await db.get(MODELS["matches"], trip.match_id) if trip else None
            source = await db.get(MODELS["loads"], match.load_id) if match else None
            load = await db.get(MODELS["loads"], row.load_id)
            if source and load:
                pairs.append((source.data["destination"], load.data["origin"]))
    await refresh_routes(pairs)
