"""Read-only, two-shipment pre-departure planning. No reservations or mutations."""
import hashlib
import json
from datetime import timedelta
from itertools import combinations, permutations
from sqlalchemy import select
from app.core.errors import require
from app.core.security import now
from app.db.models import MODELS, Party
from app.services.matching import distance, dt, score, matching_config


def fingerprint(truck, loads, max_km, max_minutes):
    return hashlib.sha256(json.dumps([truck,loads,float(max_km),int(max_minutes)],sort_keys=True,separators=(",",":")).encode()).hexdigest()

def plan_pair(first, second, truck, current, max_km=30, max_minutes=60):
    loads = {load['id']: load for load in (first, second)}
    # Free-text restrictions cannot safely be interpreted as compatibility rules.
    if len(loads) != 2 or any(load.get('transportMode') != 'SHARED'
        or load.get('cargoType') != 'GENERAL_PALLETISED'
        or load.get('sharingRestrictions', '').strip()
        or load.get('specialRequirements', '').strip()
        or load.get('trucksRequired', 1) != 1
        or (load.get('volumeM3') or 0) <= 0 for load in loads.values()):
        return None
    if not truck.get('allowLoadSharing') or truck.get('status') != 'AVAILABLE' or not truck.get('volumeCapacityM3'):
        return None
    events = [(load['id'], kind) for load in loads.values() for kind in ('PICKUP', 'DELIVERY')]
    # Phase 2 supports direct shipments only; intermediate stops need a later planner.
    if any(len(load.get('stops', [])) > 2 for load in loads.values()):
        return None
    baseline = min(distance(truck['currentLocation'], a['origin']) + distance(a['origin'], a['destination'])
        + distance(a['destination'], b['origin']) + distance(b['origin'], b['destination'])
        for a, b in ((first, second), (second, first)))
    best = None
    for order in permutations(events):
        onboard, picked, stops = set(), set(), []
        place = truck['currentLocation']
        clock = max(current, dt(truck['availableFrom']))
        total_km, peak_kg, peak_m3, overlap = 0., 0., 0., False
        valid = True
        for ident, kind in order:
            load = loads[ident]
            if kind == 'DELIVERY' and ident not in onboard:
                valid = False; break
            destination = load['origin'] if kind == 'PICKUP' else load['destination']
            km = distance(place, destination)
            total_km += km
            clock += timedelta(minutes=km / 50 * 60)
            if kind == 'PICKUP':
                clock = max(clock, dt(load['pickupWindow']['from']))
                if clock > dt(load['pickupWindow']['to']):
                    valid = False; break
                onboard.add(ident); picked.add(ident)
            else:
                if clock > dt(load['deliveryBy']):
                    valid = False; break
                onboard.remove(ident)
            kg = sum(loads[item]['weightKg'] for item in onboard)
            volume = sum(loads[item]['volumeM3'] for item in onboard)
            if kg > truck['payloadCapacityKg'] or volume > truck['volumeCapacityM3']:
                valid = False; break
            overlap |= len(onboard) == 2
            peak_kg, peak_m3 = max(peak_kg, kg), max(peak_m3, volume)
            stops.append({'loadId': ident, 'kind': kind, 'place': destination,
                'arrivalAt': clock.isoformat(), 'onboardKg': kg, 'onboardM3': volume,
                'remainingKg': round(truck['payloadCapacityKg'] - kg, 1),
                'remainingM3': round(truck['volumeCapacityM3'] - volume, 1)})
            clock += timedelta(minutes=15)  # Explicit handling allowance at every stop.
            place = destination
        if not valid or not overlap or len(picked) != 2:
            continue
        if not truck.get('alwaysAvailable') and clock > dt(truck['availableTo']):
            continue
        # Compare to each customer's direct journey, including extra handling/wait.
        extra_km, extra_minutes = 0., 0.
        for load in loads.values():
            pickup = next(i for i, stop in enumerate(stops) if stop['loadId'] == load['id'] and stop['kind'] == 'PICKUP')
            delivery = next(i for i, stop in enumerate(stops) if stop['loadId'] == load['id'] and stop['kind'] == 'DELIVERY')
            direct = distance(load['origin'], load['destination'])
            shared = sum(distance(stops[i-1]['place'], stops[i]['place']) for i in range(pickup+1, delivery+1))
            elapsed = (dt(stops[delivery]['arrivalAt']) - dt(stops[pickup]['arrivalAt'])).total_seconds()/60
            extra_km = max(extra_km, max(0, shared - direct))
            extra_minutes = max(extra_minutes, max(0, elapsed - 15 - direct/50*60))
        if extra_km > max_km or extra_minutes > max_minutes:
            continue
        result = {'stops': stops, 'distanceKm': round(total_km, 1),
            'extraKm': round(extra_km, 1), 'extraMinutes': round(extra_minutes),
            'peakKg': peak_kg, 'peakM3': peak_m3,
            'estimatedEmptyKmSaved': round(max(0, baseline-total_km), 1),
            'planningEstimate': True, 'handlingMinutesPerStop': 15}
        if best is None or total_km < best['distanceKm']:
            best = result
    return best


def list_recommendations(db, party, max_km=30, max_minutes=60):
    org = db.info.get('active_organisation_id')
    require(org and party.data.get('role') == 'TRANSPORTER', 'Choose a transporter organisation', 403)
    truck_model, load_model = MODELS['trucks'], MODELS['loads']
    truck_records = list(db.scalars(select(truck_model).where(truck_model.organisation_id == org).order_by(truck_model.id).limit(51)))
    trucks = [r.data for r in truck_records[:50]]
    # Bounded shortlist avoids loading all historical shipment records.
    records = list(db.scalars(select(load_model).where(
        load_model.data['status'].as_string() == 'POSTED',
        load_model.data['transportMode'].as_string() == 'SHARED'
    ).order_by(load_model.id).limit(101)))
    parties = {r.id: r.data for r in db.scalars(select(Party).where(Party.id.in_(
        {load.data['ownerId'] for load in records} | {t['transporterId'] for t in trucks}))) }
    config, current, items = matching_config(db), now(), []
    for truck in trucks:
        if not truck.get('allowLoadSharing') or truck.get('status') != 'AVAILABLE':
            continue
        candidates = []
        for record in records[:100]:
            load = record.data
            result = score(load, truck, parties.get(truck['transporterId'], {}), parties.get(load['ownerId'], {}), config)
            if result['passed'] and result['score'] >= config['minimumScore']:
                candidates.append(load)
        candidates.sort(key=lambda load: (distance(truck['currentLocation'], load['origin']), load['id']))
        for first, second in combinations(candidates[:20], 2):
            plan = plan_pair(first, second, truck, current, max_km, max_minutes)
            if plan:
                items.append({'id': f"{truck['id']}:{first['id']}:{second['id']}",
                    'truck': {key: truck.get(key) for key in ('id','registration','bodyType','payloadCapacityKg','volumeCapacityM3')},
                    'reviewHash': fingerprint(truck,[first,second],max_km,max_minutes),
                    'shipments': [{'id': load['id'], 'weightKg': load['weightKg'], 'volumeM3': load['volumeM3']} for load in (first,second)],
                    **plan})
    items.sort(key=lambda item: (item['extraMinutes'], item['extraKm'], item['id']))
    return {'items': items[:30], 'generatedAt': current.isoformat(), 'shortlistLimited': len(records)>100 or len(truck_records)>50,
        'limits': {'maxExtraKm': max_km, 'maxExtraMinutes': max_minutes}, 'recommendationsOnly': True}
