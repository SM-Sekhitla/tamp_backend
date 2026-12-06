"""Offline HTTP contract simulation of the existing Valhalla integration."""

import json
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from app.core.config import settings
from app.db.models import PlatformSetting
from app.services.return_routing import cached_route, refresh_routes, route_key

from .conftest import async_run, db_call

A = {"lat": -25.75, "lng": 28.23}
B = {"lat": -25.70, "lng": 28.20}


@contextmanager
def provider(status=200):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            calls.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(
                json.dumps(
                    {
                        "trip": {
                            "summary": {"length": 12.4, "time": 1800},
                            "legs": [
                                {
                                    "shape": {
                                        "type": "LineString",
                                        "coordinates": [[28.23, -25.75], [28.20, -25.70]],
                                    }
                                }
                            ],
                        }
                    }
                ).encode()
            )

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


def refresh():
    async def run():
        from app.services.maps import close_provider_client

        try:
            await refresh_routes([(A, B), (A, B)])
        finally:
            await close_provider_client()

    async_run(run())


def test_road_route_uses_truck_costing_and_shared_cache(monkeypatch):
    with provider() as (url, calls):
        monkeypatch.setattr(settings, "return_load_road_routing_enabled", True)
        monkeypatch.setattr(settings, "routing_provider", "valhalla")
        monkeypatch.setattr(settings, "valhalla_url", url)
        refresh()
        refresh()
        assert len(calls) == 1
        assert calls[0]["costing"] == "truck"
        result = db_call(lambda db: cached_route(db, A, B))
        assert result["provider"] == "valhalla"
        assert result["distanceKm"] == 12.4
        assert result["durationMin"] == 30
        assert result["trafficAware"] is False
        assert db_call(lambda db: db.get(PlatformSetting, route_key(A, B)))


def test_provider_failure_uses_labelled_fallback(monkeypatch):
    with provider(status=503) as (url, calls):
        monkeypatch.setattr(settings, "return_load_road_routing_enabled", True)
        monkeypatch.setattr(settings, "routing_provider", "valhalla")
        monkeypatch.setattr(settings, "valhalla_url", url)
        refresh()
        result = db_call(lambda db: cached_route(db, A, B))
        assert result["provider"] == "estimated"
        assert result["durationMin"] > 0
        assert len(calls) == 1


def test_disabled_feature_never_sends_coordinates(monkeypatch):
    with provider() as (url, calls):
        monkeypatch.setattr(settings, "return_load_road_routing_enabled", False)
        monkeypatch.setattr(settings, "valhalla_url", url)
        refresh()
        assert not calls
        assert db_call(lambda db: cached_route(db, A, B))["provider"] == "estimated"


def test_road_time_rejects_a_pickup_that_fallback_would_allow():
    from app.services.return_loads import DEFAULTS, project, recommend
    from tests.return_loads_unit import ReturnLoadTests

    sample = ReturnLoadTests()
    sample.setUp()
    projection = project(sample.trip, sample.active_load, sample.truck, DEFAULTS, sample.current)
    assert sample.result() is not None
    result = recommend(
        sample.load,
        sample.truck,
        sample.trip,
        projection,
        DEFAULTS,
        sample.party,
        sample.party,
        sample.config,
        {"distanceKm": 20, "durationMin": 600, "provider": "valhalla"},
    )
    assert result is None
