import asyncio
from types import SimpleNamespace

from app.core.errors import AppError
from app.services import maps


def route_input():
    return SimpleNamespace(
        origin=SimpleNamespace(lat=-25.7479, lng=28.2293),
        destination=SimpleNamespace(lat=-25.7258, lng=28.2437),
        waypoints=[],
    )


def test_route_falls_back_when_provider_is_unavailable(monkeypatch):
    async def unavailable(*_args, **_kwargs):
        raise AppError("Mapping provider unavailable", 503)

    monkeypatch.setattr(maps, "provider_request", unavailable)
    result = asyncio.run(maps.route(route_input()))

    assert result["provider"] == "estimated"
    assert result["distanceKm"] > 0
    assert result["durationMin"] > 0
    assert len(result["geometry"]["coordinates"]) == 2
    assert maps.verify_route_token(result["routeToken"])["route"]["provider"] == "estimated"


def test_route_falls_back_when_provider_returns_no_legs(monkeypatch):
    async def empty_route(*_args, **_kwargs):
        return {"trip": {"legs": []}}

    monkeypatch.setattr(maps, "provider_request", empty_route)
    result = asyncio.run(maps.route(route_input()))

    assert result["provider"] == "estimated"
    assert result["expiresAt"]


def test_real_route_preserves_turn_instructions_and_leg_offsets(monkeypatch):
    monkeypatch.setattr(maps.settings, "routing_provider", "valhalla")
    monkeypatch.setattr(maps.settings, "valhalla_url", "http://routing-test")
    async def road(*args, **kwargs):
        return {"trip": {"summary": {"length": 2, "time": 120}, "legs": [
            {"shape": {"type": "LineString", "coordinates": [[28, -25], [28.01, -25]]},
             "maneuvers": [{"instruction": "Turn right", "verbal_pre_transition_instruction": "Turn right onto Test Road", "begin_shape_index": 1, "end_shape_index": 1, "type": 10}]},
            {"shape": {"type": "LineString", "coordinates": [[28.01, -25], [28.02, -25]]},
             "maneuvers": [{"instruction": "Arrive", "begin_shape_index": 1, "end_shape_index": 1, "type": 4}]},
        ]}}
    monkeypatch.setattr(maps, "provider_request", road)
    result = asyncio.run(maps.route(route_input()))
    assert result["maneuvers"][0]["instruction"] == "Turn right onto Test Road"
    assert result["maneuvers"][1]["beginShapeIndex"] == 2
    assert len(result["geometry"]["coordinates"]) == 3
    assert maps.verify_route_token(result["routeToken"])["route"]["maneuvers"] == result["maneuvers"]
