"""Signed road review and exact-order schedule validation for shared shipments."""
from datetime import timedelta
from math import isfinite
from types import SimpleNamespace

from app.core.errors import require
from app.core.security import now
from app.services.maps import _route_token, verify_route_token
from app.services.matching import dt
from app.services.shared_loads import shareable


def near(first, second):
    return all(abs(first[axis] - second[axis]) < 0.000001 for axis in ('lat', 'lng'))


def verified_leg(token, origin, destination):
    proof = verify_route_token(token)
    require(near(proof['origin'], origin) and near(proof['destination'], destination)
            and not proof.get('waypoints'), 'Road route does not match the reviewed stop order', 409)
    route = proof['route']
    require(all(isinstance(route.get(key), (int, float)) and not isinstance(route[key], bool)
                and isfinite(route[key]) and route[key] >= 0 for key in ('distanceKm', 'durationMin')),
            'Road distance and duration must be valid', 409)
    require(route.get('provider') in ('valhalla', 'tomtom')
            or (near(origin, destination) and route['distanceKm'] == 0 and route['durationMin'] == 0),
            'Road routing is unavailable. Retry before sending a shared proposal; estimates cannot be approved.', 409)
    return route


def schedule(plan, truck, loads, routes, direct_routes, current, max_km, max_minutes):
    """Recompute the signed stop order with real leg durations and customer detours."""
    by_id = {load['id']: load for load in loads}
    require(len(by_id) == 2 and all(shareable(load) for load in loads), 'Shipment sharing eligibility changed', 409)
    require(truck.get('allowLoadSharing') and truck.get('volumeCapacityM3'), 'Vehicle cannot carry shared freight', 409)
    require(len(plan['stops']) == len(routes) == 4 and set(direct_routes) == set(by_id), 'Validate every shared and direct route leg', 422)
    clock = max(current, dt(truck['availableFrom']))
    departure = clock
    onboard, picked, delivered, stops = set(), set(), set(), []
    peak_kg = peak_m3 = 0
    overlap = False
    for stop, route in zip(plan['stops'], routes):
        ident, kind = stop['loadId'], stop['kind']
        require(ident in by_id and kind in ('PICKUP', 'DELIVERY'), 'Invalid shared stop order', 409)
        load = by_id[ident]
        require(near(stop['place'], load['origin'] if kind == 'PICKUP' else load['destination']), 'Shipment route changed', 409)
        clock += timedelta(minutes=route['durationMin'])
        if kind == 'PICKUP':
            require(ident not in picked, 'Duplicate shared pickup', 409)
            clock = max(clock, dt(load['pickupWindow']['from']))
            require(clock <= dt(load['pickupWindow']['to']), 'Road route misses a pickup window; review a new plan', 409)
            onboard.add(ident)
            picked.add(ident)
        else:
            require(ident in onboard and ident not in delivered, 'Delivery must follow its pickup', 409)
            require(clock <= dt(load['deliveryBy']), 'Road route misses a delivery deadline; review a new plan', 409)
            onboard.remove(ident)
            delivered.add(ident)
        kg = sum(by_id[item]['weightKg'] for item in onboard)
        volume = sum(by_id[item]['volumeM3'] for item in onboard)
        require(kg <= truck['payloadCapacityKg'] and volume <= truck['volumeCapacityM3'], 'Shared freight exceeds vehicle capacity', 409)
        overlap |= len(onboard) == 2
        peak_kg, peak_m3 = max(peak_kg, kg), max(peak_m3, volume)
        stops.append({**stop, 'arrivalAt': clock.isoformat(), 'onboardKg': kg, 'onboardM3': volume,
                      'remainingKg': round(truck['payloadCapacityKg'] - kg, 1),
                      'remainingM3': round(truck['volumeCapacityM3'] - volume, 1)})
        clock += timedelta(minutes=15)
    require(overlap and delivered == set(by_id) and not onboard, 'Shared route must carry both shipments together', 409)
    require(truck.get('alwaysAvailable') or clock <= dt(truck['availableTo']), 'Road route exceeds vehicle availability', 409)
    extra_km = extra_minutes = 0
    for ident, direct in direct_routes.items():
        pickup = next(i for i, stop in enumerate(stops) if stop['loadId'] == ident and stop['kind'] == 'PICKUP')
        delivery = next(i for i, stop in enumerate(stops) if stop['loadId'] == ident and stop['kind'] == 'DELIVERY')
        shared_km = sum(routes[i]['distanceKm'] for i in range(pickup + 1, delivery + 1))
        elapsed = (dt(stops[delivery]['arrivalAt']) - dt(stops[pickup]['arrivalAt'])).total_seconds() / 60
        extra_km = max(extra_km, shared_km - direct['distanceKm'])
        extra_minutes = max(extra_minutes, elapsed - 15 - direct['durationMin'])
    require(extra_km <= max_km + 0.000001 and extra_minutes <= max_minutes + 0.000001,
            'Road route exceeds the agreed per-shipment detour limits; review another plan', 409)
    # Approximate distance savings must not survive replacement by real road routes.
    result = {key: value for key, value in plan.items() if key not in ('estimatedTotalKmSaved', 'estimatedEmptyKmSaved')}
    return {**result, 'stops': stops, 'routes': routes, 'directRoutes': direct_routes,
            'distanceKm': round(sum(route['distanceKm'] for route in routes), 3),
            'durationMinutes': round((clock - departure).total_seconds() / 60, 1),
            'extraKm': round(extra_km, 3), 'extraMinutes': round(extra_minutes, 1),
            'peakKg': peak_kg, 'peakM3': peak_m3, 'roadValidated': True, 'planningEstimate': False,
            'handlingMinutesPerStop': 15, 'departureAt': departure.isoformat(), 'completionAt': clock.isoformat()}


def unchanged(reviewed, fresh):
    # Numerical tolerance only; do not silently extend customer-approved timing.
    require(fresh['distanceKm'] <= reviewed['distanceKm'] + 1
            and all(dt(new['arrivalAt']) <= dt(old['arrivalAt']) + timedelta(minutes=1)
                    for old, new in zip(reviewed['stops'], fresh['stops'])),
            'Road route or departure time changes the approved schedule. Request fresh customer approvals.', 409)


def sign_review(plan, org, source_hash, max_km, max_minutes):
    # Reuse the mapping service's signed, ten-minute proof envelope. Purpose and
    # organisation bindings prevent a route proof being used as a commercial review.
    payload = {'purpose': 'SHARED_ROAD_REVIEW', 'organisationId': org, 'sourceReviewHash': source_hash,
               'maxExtraKm': max_km, 'maxExtraMinutes': max_minutes, 'plan': plan}
    origin, destination = plan['stops'][0]['place'], plan['stops'][-1]['place']
    token, expires = _route_token(payload, SimpleNamespace(**origin), SimpleNamespace(**destination))
    return {'plan': plan, 'validationToken': token, 'expiresAt': expires}


def read_review(token, org, source_hash, recommendation_id, max_km, max_minutes):
    proof = verify_route_token(token)['route']
    require(proof.get('purpose') == 'SHARED_ROAD_REVIEW' and proof.get('organisationId') == org
            and proof.get('sourceReviewHash') == source_hash and proof.get('plan', {}).get('id') == recommendation_id
            and proof.get('maxExtraKm') == max_km and proof.get('maxExtraMinutes') == max_minutes,
            'Road review does not match this organisation, shared plan or detour limits. Validate it again.', 409)
    return proof['plan']


def validate(db, party, payload):
    from app.services.records import needed
    from app.services.shared_loads import list_recommendations
    items = list_recommendations(db, party, payload.maxExtraKm, payload.maxExtraMinutes)['items']
    plan = next((item for item in items if item['id'] == payload.recommendationId and item['reviewHash'] == payload.reviewHash), None)
    require(plan is not None, 'This shared plan changed or is no longer eligible. Refresh suggestions.', 409)
    truck = needed(db, 'trucks', plan['truck']['id']).data
    loads = [needed(db, 'loads', item['id']).data for item in plan['shipments']]
    routes, origin = [], truck['currentLocation']
    for stop, token in zip(plan['stops'], payload.routeTokens):
        routes.append(verified_leg(token, origin, stop['place']))
        origin = stop['place']
    direct = {}
    for load, token in zip(loads, payload.directRouteTokens):
        route = verified_leg(token, load['origin'], load['destination'])
        direct[load['id']] = {key: route[key] for key in ('provider', 'distanceKm', 'durationMin')}
    plan = schedule(plan, truck, loads, routes, direct, now(), payload.maxExtraKm, payload.maxExtraMinutes)
    plan['validatedAt'] = now().isoformat()
    return sign_review(plan, db.info['active_organisation_id'], payload.reviewHash, payload.maxExtraKm, payload.maxExtraMinutes)
