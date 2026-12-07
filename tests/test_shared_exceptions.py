from types import SimpleNamespace
from uuid import uuid4
from sqlalchemy import select
from app.db.models import SharedJourney, OrganisationMembership, SharedInvoice
from app.services.records import needed
from app.services.maps import _route_token
from .conftest import db_call, login
from .test_shared_journeys import ready, activate
from .test_shared_finance import delivered_fixture, command as finance_command


def command(client, job, action, *, request_id=None, **kwargs):
    return client.post(f"/api/v1/shared-journeys/{job['id']}/exceptions", json={
        'action': action, 'revision': job['revision'], 'requestId': request_id or str(uuid4()),
        'reason': 'Test operational reason', **kwargs})


def driver_ready(client, accounts, job, start=False):
    login(client, 'carrier')
    response = client.post(f"/api/v1/shared-journeys/{job['id']}/assign", json={'driverId': accounts['driver']['id']})
    assert response.status_code == 200, response.text
    def primary(db):
        row = db.get(SharedJourney, job['id'])
        for member in db.scalars(select(OrganisationMembership).where(OrganisationMembership.user_id == accounts['driver']['id'])):
            member.is_primary = member.organisation_id == row.supplier_id
    db_call(primary)
    login(client, 'driver')
    job = response.json()
    job = action(client, job, 'ACCEPT').json()
    return action(client, job, 'START').json() if start else job


def action(client, job, action, **kwargs):
    return client.post(f"/api/v1/shared-journeys/{job['id']}/action", json={'action': action, 'revision': job['revision'], **kwargs})


def remaining_tokens(job):
    def sign(db):
        row = db.get(SharedJourney, job['id'])
        from app.db.models import SharedLoadAgreement
        agreement = db.get(SharedLoadAgreement, row.agreement_id)
        origin = needed(db, 'trucks', agreement.truck_id).data['currentLocation']; values = []
        for stop in row.data['stops']:
            if stop['status'] != 'PENDING': continue
            dest = stop['place']; same = origin['lat'] == dest['lat'] and origin['lng'] == dest['lng']
            route = {'provider': 'valhalla', 'distanceKm': 0 if same else 10, 'durationMin': 0 if same else 10,
                'geometry': {'type': 'LineString', 'coordinates': [[origin['lng'], origin['lat']], [dest['lng'], dest['lat']]]}}
            values.append(_route_token(route, SimpleNamespace(**origin), SimpleNamespace(**dest))[0]); origin = dest
        return values
    return db_call(sign)


def test_customer_cancellation_revalidation_and_remaining_delivery(client, accounts):
    record = ready(client, accounts); job = activate(client, record).json()
    job = driver_ready(client, accounts, job)
    old_driver_job = job
    login(client, 'owner')
    assert command(client, job, 'CANCEL_SHIPMENT', loadId='LD-shared-1').status_code == 404
    assert command(client, job, 'CANCEL_JOURNEY').status_code == 403
    ident = str(uuid4())
    response = command(client, job, 'CANCEL_SHIPMENT', loadId='LD-shared-0', repost=True, request_id=ident)
    assert response.status_code == 200, response.text
    assert response.json()['allocations'][0]['status'] == 'CANCELLED'
    assert command(client, job, 'CANCEL_SHIPMENT', loadId='LD-shared-0', repost=True, request_id=ident).json() == response.json()
    assert command(client, response.json(), 'CANCEL_SHIPMENT', loadId='LD-shared-0', repost=True, request_id=ident).status_code == 200
    assert db_call(lambda db:needed(db, 'trucks', 'TR-test').data['status']) == 'RESERVED'
    assert db_call(lambda db:needed(db, 'loads', 'LD-shared-0').data['status']) == 'POSTED'
    login(client, 'driver')
    assert action(client, old_driver_job, 'START').status_code == 404
    login(client, 'carrier'); job = client.get('/api/v1/shared-journeys').json()[0]
    assert job['driverId'] is None and job['routeNeedsReview']
    assert client.post(f"/api/v1/shared-journeys/{job['id']}/assign", json={'driverId': accounts['driver']['id']}).status_code == 409
    stale = {**job, 'revision': job['revision'] - 1}
    assert command(client, stale, 'VALIDATE_ROUTE', routeTokens=remaining_tokens(job)).status_code == 409
    response = command(client, job, 'VALIDATE_ROUTE', routeTokens=remaining_tokens(job))
    assert response.status_code == 200, response.text
    job = driver_ready(client, accounts, response.json(), start=True)
    assert job['status'] == 'IN_PROGRESS'
    for _ in range(2):
        point = job['stops'][job['nextStop']]['place']
        response = action(client, job, 'COMPLETE_STOP', recipientName='Recipient', lat=point['lat'], lng=point['lng'], accuracyM=5)
        assert response.status_code == 200, response.text
        job = response.json()
    assert job['status'] == 'COMPLETED' and job['progressPct'] == 100
    assert sorted(item['status'] for item in job['allocations']) == ['CANCELLED', 'DELIVERED']
    assert db_call(lambda db:needed(db, 'loads', 'LD-shared-0').data['status']) == 'POSTED'
    assert db_call(lambda db:len(list(db.scalars(select(SharedInvoice))))) == 1


def test_entire_journey_cancel_release_and_reason_retry(client, accounts):
    job = activate(client, ready(client, accounts)).json()
    assert command(client, job, 'CANCEL_JOURNEY', reason='   ').status_code == 422
    ident = str(uuid4())
    response = command(client, job, 'CANCEL_JOURNEY', request_id=ident)
    assert response.status_code == 200, response.text
    assert response.json()['status'] == 'CANCELLED'
    assert command(client, job, 'CANCEL_JOURNEY', request_id=ident).json() == response.json()
    assert command(client, job, 'CANCEL_JOURNEY', reason='Different reason', request_id=ident).status_code == 409
    assert db_call(lambda db:needed(db, 'trucks', 'TR-test').data['status']) == 'AVAILABLE'
    assert all(db_call(lambda db:needed(db, 'loads', key).data['status']) == 'POSTED' for key in ['LD-shared-0', 'LD-shared-1'])
    login(client, 'outsider')
    assert command(client, response.json(), 'REPORT', kind='DELAY').status_code == 404


def test_pauses_resume_only_after_all_issues_resolved_and_scope(client, accounts):
    job = activate(client, ready(client, accounts)).json()
    job = driver_ready(client, accounts, job, start=True)
    assert command(client, job, 'CANCEL_SHIPMENT', loadId='LD-shared-0').status_code == 403
    response = command(client, job, 'REPORT', kind='BREAKDOWN', loadId='LD-shared-0')
    assert response.status_code == 200, response.text
    job = response.json(); assert job['status'] == 'EXCEPTION'
    point = job['stops'][job['nextStop']]['place']
    assert action(client, job, 'COMPLETE_STOP', recipientName='Blocked', lat=point['lat'], lng=point['lng'], accuracyM=5).status_code == 409
    login(client, 'carrier')
    assert command(client, job, 'CANCEL_JOURNEY').status_code == 409
    job = command(client, job, 'REPORT', kind='DELAY', loadId='LD-shared-1').json()
    assert command(client, job, 'RESOLVE', exceptionId=job['exceptions'][0]['id']).status_code == 403
    login(client, 'owner'); own = client.get('/api/v1/shared-journeys').json()[0]
    assert len(own['exceptions']) == 1 and own['exceptions'][0]['loadIds'] == ['LD-shared-0']
    assert 'commands' not in own
    login(client, 'admin'); job = client.get('/api/v1/shared-journeys').json()[0]
    assert job['isAdmin'] and len(job['exceptions']) == 2
    job = command(client, job, 'RESOLVE', exceptionId=job['exceptions'][0]['id']).json()
    assert job['status'] == 'EXCEPTION'
    job = command(client, job, 'RESOLVE', exceptionId=job['exceptions'][1]['id']).json()
    assert job['status'] == 'IN_PROGRESS'


def test_invoice_protection_and_independent_operational_holds(client, accounts):
    delivered_fixture(client, accounts)
    login(client, 'admin')
    assert client.post('/api/v1/shared-finance/reconcile', json={}).status_code == 200
    invoices = client.get('/api/v1/shared-finance').json()
    first = next(i for i in invoices if i['loadId'] == 'LD-shared-0')
    second = next(i for i in invoices if i['loadId'] == 'LD-shared-1')
    login(client, 'owner'); job = client.get('/api/v1/shared-journeys').json()[0]
    assert command(client, job, 'CANCEL_SHIPMENT', loadId='LD-shared-0').status_code == 409
    job = command(client, job, 'REPORT', kind='FAILED_DELIVERY', loadId='LD-shared-0').json()
    assert job['status'] == 'COMPLETED' and job['allocations'][0]['status'] == 'DELIVERED'
    login(client, 'admin')
    invoices = client.get('/api/v1/shared-finance').json()
    assert len(next(i for i in invoices if i['id'] == first['id'])['exceptionHolds']) == 1
    assert next(i for i in invoices if i['id'] == second['id'])['exceptionHolds'] == []
    assert finance_command(client, first, 'RECORD_PAYMENT').status_code == 200
    assert finance_command(client, first, 'HOLD', note='Finance query').status_code == 200
    assert finance_command(client, first, 'RELEASE_HOLD').status_code == 200
    assert finance_command(client, first, 'RELEASE_PAYOUT').status_code == 409
    assert finance_command(client, second, 'RECORD_PAYMENT').status_code == 200
    assert finance_command(client, second, 'RELEASE_PAYOUT').status_code == 200
    job = client.get('/api/v1/shared-journeys').json()[0]
    assert command(client, job, 'RESOLVE', exceptionId=job['exceptions'][0]['id']).status_code == 200
    assert finance_command(client, first, 'RELEASE_PAYOUT').status_code == 200
    assert db_call(lambda db:len(list(db.scalars(select(SharedInvoice))))) == 2
