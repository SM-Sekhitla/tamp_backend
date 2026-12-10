from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.core.security import now
from app.db.models import SharedLoadAgreement
from app.services.maps import _route_token
from app.services.records import needed
from .conftest import db_call, login
from .test_shared_load_endpoint import seed_shared


def signed_route(origin, destination, *, provider='valhalla', km=None, minutes=None):
    same = origin['lat'] == destination['lat'] and origin['lng'] == destination['lng']
    route = {'provider': provider, 'distanceKm': km if km is not None else 0 if same else 10,
             'durationMin': minutes if minutes is not None else 0 if same else 10,
             'geometry': {'type': 'LineString', 'coordinates': [
                 [origin['lng'], origin['lat']], [destination['lng'], destination['lat']]]}}
    return _route_token(route, SimpleNamespace(**origin), SimpleNamespace(**destination))[0]


def proofs(plan, provider='valhalla'):
    def create(db):
        origin = needed(db, 'trucks', plan['truck']['id']).data['currentLocation']
        tokens = []
        for stop in plan['stops']:
            tokens.append(signed_route(origin, stop['place'], provider=provider))
            origin = stop['place']
        direct = []
        for shipment in plan['shipments']:
            load = needed(db, 'loads', shipment['id']).data
            direct.append(signed_route(load['origin'], load['destination'], provider=provider))
        return {'routeTokens': tokens, 'directRouteTokens': direct}
    return db_call(create)


def source(client, accounts):
    seed_shared(accounts)
    login(client, 'carrier')
    item = client.get('/api/v1/shared-loads').json()['items'][0]
    return item, {'recommendationId': item['id'], 'reviewHash': item['reviewHash'], **proofs(item)}


def test_review_is_readonly_signed_and_required_before_proposal(client, accounts):
    item, payload = source(client, accounts)
    response = client.post('/api/v1/shared-loads/validate', json=payload)
    assert response.status_code == 200, response.text
    review = response.json()
    assert review['plan']['roadValidated'] and not review['plan']['planningEstimate']
    assert review['plan']['distanceKm'] == 10
    assert len(review['plan']['routes']) == 4
    assert len(review['plan']['directRoutes']) == 2
    assert 'estimatedTotalKmSaved' not in review['plan']
    assert db_call(lambda db: list(db.scalars(select(SharedLoadAgreement)))) == []
    assert db_call(lambda db: needed(db, 'trucks', item['truck']['id']).data['status']) == 'AVAILABLE'
    commercial = {'recommendationId': item['id'], 'reviewHash': item['reviewHash'],
                  'rates': {load['id']: 100 for load in item['shipments']}, 'agreed': True}
    assert client.post('/api/v1/shared-loads/agreements', json=commercial).status_code in (400, 422)
    response = client.post('/api/v1/shared-loads/agreements', json={**commercial, 'validationToken': review['validationToken']})
    assert response.status_code == 200, response.text
    record = response.json()
    assert record['roadValidated']
    stored = db_call(lambda db: deepcopy(db.get(SharedLoadAgreement, record['id']).data))
    assert stored['plan'] == review['plan']
    assert [stop['arrivalAt'] for stop in record['stops']] == [stop['arrivalAt'] for stop in review['plan']['stops']]


@pytest.mark.parametrize('failure', ['estimated', 'endpoint', 'expired', 'pickup', 'detour_distance', 'detour_time', 'incomplete'])
def test_invalid_road_review_never_creates_agreement_or_hold(client, accounts, monkeypatch, failure):
    item, payload = source(client, accounts)
    pickup, delivery = item['stops'][0]['place'], item['stops'][2]['place']
    if failure == 'estimated':
        payload.update(proofs(item, 'estimated'))
    elif failure == 'endpoint':
        payload['routeTokens'][0] = signed_route({**pickup, 'lat': -24}, pickup)
    elif failure == 'expired':
        monkeypatch.setattr('app.services.maps.now', lambda: now() + timedelta(minutes=11))
    elif failure == 'pickup':
        payload['routeTokens'][0] = signed_route(pickup, pickup, minutes=600)
    elif failure == 'detour_distance':
        payload['routeTokens'][2] = signed_route(pickup, delivery, km=100)
    elif failure == 'detour_time':
        payload['routeTokens'][2] = signed_route(pickup, delivery, minutes=100)
    else:
        payload['routeTokens'].pop()
    response = client.post('/api/v1/shared-loads/validate', json=payload)
    assert response.status_code in (400, 409, 422), response.text
    assert db_call(lambda db: list(db.scalars(select(SharedLoadAgreement)))) == []
    assert db_call(lambda db: needed(db, 'trucks', item['truck']['id']).data['status']) == 'AVAILABLE'


def test_review_proof_cannot_be_tampered_rebound_or_used_by_another_supplier(client, accounts):
    item, payload = source(client, accounts)
    response = client.post('/api/v1/shared-loads/validate', json=payload)
    assert response.status_code == 200, response.text
    proof = response.json()['validationToken']
    commercial = {'recommendationId': item['id'], 'reviewHash': item['reviewHash'],
                  'rates': {load['id']: 100 for load in item['shipments']}, 'agreed': True}
    tampered = ('A' if proof[0] != 'A' else 'B') + proof[1:]
    for overrides in ({'validationToken': tampered}, {'validationToken': proof, 'maxExtraKm': 29}):
        assert client.post('/api/v1/shared-loads/agreements', json={**commercial, **overrides}).status_code == 409
    login(client, 'outsider')
    assert client.post('/api/v1/shared-loads/agreements', json={**commercial, 'validationToken': proof}).status_code == 409
    assert client.post('/api/v1/shared-loads/validate', json=payload).status_code == 409


def test_changed_dispatch_route_requires_new_approvals_without_creating_trip(client, accounts):
    from .test_shared_journeys import ready, tokens
    from app.db.models import SharedJourney
    record = ready(client, accounts)
    fresh = tokens(record)
    plan = db_call(lambda db: deepcopy(db.get(SharedLoadAgreement, record['id']).data['plan']))
    # Still within the broad detour allowance, but later than the approved arrival.
    fresh[2] = signed_route(plan['stops'][1]['place'], plan['stops'][2]['place'], minutes=20, km=10)
    response = client.post(f"/api/v1/shared-loads/agreements/{record['id']}/activate",
                           json={'termsHash': record['termsHash'], 'routeTokens': fresh})
    assert response.status_code == 409, response.text
    assert 'fresh customer approvals' in response.text
    assert db_call(lambda db: list(db.scalars(select(SharedJourney)))) == []
    assert client.get('/api/v1/shared-loads/agreements').json()[0]['status'] == 'AGREED'
