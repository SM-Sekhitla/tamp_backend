"""Independent cancellations, operational pauses and shipment-scoped settlement holds."""
from copy import deepcopy
from datetime import timedelta
import hashlib
import json
from sqlalchemy import select
from app.api.deps import is_admin
from app.core.errors import require
from app.core.security import iso, new_id, now
from app.db.models import SharedJourney, SharedLoadAgreement, SharedInvoice, Party
from app.services.domain import audit, lock_domain
from app.services.records import needed, put
from app.services.rbac import require_permission
from app.services.notifications import notify_organisation, notify_user
from app.services.matching import dt
from app.services.maps import verify_route_token

TERMINAL = {'COMPLETED', 'CANCELLED'}


def open_issues(data, load_id=None):
    return [item for item in data.get('exceptions', []) if item['status'] == 'OPEN' and (load_id is None or load_id in item['loadIds'])]


def notify(db, row, load_ids, title):
    agreement = db.get(SharedLoadAgreement, row.agreement_id)
    orgs = {row.supplier_id, *(s['organisationId'] for s in agreement.data['shipments'] if s['id'] in load_ids)}
    for org in orgs:
        notify_organisation(db, org, title=title, detail='Review the shared shipment status and next steps in the shared-load workspace.',
            subject_type='SHARED_LOAD', subject_id=row.agreement_id,
            role_ids={'ROLE-TRANSPORTER', 'ROLE-DISPATCHER', 'ROLE-FREIGHT-OWNER', 'ROLE-CARGO-OPERATOR'})
    if row.driver_id:
        notify_user(db, row.driver_id, title=title, detail='Your shared journey changed. Refresh Shared jobs before continuing.',
            subject_type='SHARED_JOURNEY', subject_id=row.id, organisation_id=row.supplier_id)


def sync_holds(db, row, data):
    for invoice in db.scalars(select(SharedInvoice).where(SharedInvoice.journey_id == row.id)):
        holds = [{'id': item['id'], 'kind': item['kind']} for item in open_issues(data, invoice.load_id)]
        invoice.data = {**invoice.data, 'exceptionHolds': holds}


def recalculate(data):
    data['nextStop'] = next((i for i, stop in enumerate(data['stops']) if stop['status'] == 'PENDING'), len(data['stops']))
    stops = [stop for stop in data['stops'] if stop['status'] != 'SKIPPED']
    data['progressPct'] = round(sum(stop['status'] == 'COMPLETED' for stop in stops) / len(stops) * 100) if stops else 0


def validate_routes(db, row, data, payload):
    require(row.status in {'NEEDS_DRIVER', 'DECLINED'} and data.get('routeNeedsReview'), 'This journey does not need route revalidation', 409)
    agreement = db.get(SharedLoadAgreement, row.agreement_id)
    truck = needed(db, 'trucks', agreement.truck_id)
    pending = [stop for stop in data['stops'] if stop['status'] == 'PENDING']
    require(len(payload.routeTokens) == len(pending), 'Validate every remaining stop', 422)
    origin = truck.data['currentLocation']; clock = max(now(), dt(truck.data['availableFrom'])); routes = []
    near = lambda a, b: abs(a['lat'] - b['lat']) < 0.000001 and abs(a['lng'] - b['lng']) < 0.000001
    for stop, signed in zip(pending, payload.routeTokens):
        token = verify_route_token(signed); route = token['route']
        require(near(token['origin'], origin) and near(token['destination'], stop['place']) and not token.get('waypoints'), 'Route endpoints do not match the remaining stops', 409)
        require((route.get('provider') in {'tomtom', 'valhalla'} or (near(origin, stop['place']) and route.get('distanceKm') == 0)) and route.get('distanceKm', -1) >= 0 and route.get('durationMin', -1) >= 0, 'A verified road route is required', 409)
        clock += timedelta(minutes=route['durationMin'])
        load = needed(db, 'loads', stop['loadId']).data
        if stop['kind'] == 'PICKUP': clock = max(clock, dt(load['pickupWindow']['from']))
        deadline = dt(load['pickupWindow']['to'] if stop['kind'] == 'PICKUP' else load['deliveryBy'])
        require(clock <= deadline and clock <= dt(stop['arrivalAt']) + timedelta(minutes=1), 'The remaining route no longer fits the accepted schedule. Cancel and request new terms.', 409)
        clock += timedelta(minutes=15); origin = stop['place']; routes.append(route)
    require(truck.data.get('alwaysAvailable') or clock <= dt(truck.data['availableTo']), 'Route exceeds vehicle availability', 409)
    require(sum(r['distanceKm'] for r in routes) <= agreement.data['plan']['distanceKm'] + 1, 'Route exceeds the accepted road distance. Request new terms.', 409)
    data.update(routes=routes, routeNeedsReview=False)


def command(db, party, ident, payload):
    from app.services.shared_journeys import render
    lock_domain(db)
    row = db.get(SharedJourney, ident)
    require(row, 'Shared journey not found', 404)
    # Scope is checked before commands or idempotent responses can reveal records.
    render(db, party, row)
    org = db.info.get('active_organisation_id'); admin = is_admin(party)
    carrier = org == row.supplier_id and party.data['role'] != 'DRIVER'
    driver = row.driver_id == party.id and party.data['role'] == 'DRIVER'
    operation = payload.action
    permission = 'incidents.manage' if operation == 'RESOLVE' else 'incidents.report' if operation == 'REPORT' else 'dispatch.manage' if carrier or admin else 'matches.manage'
    require_permission(db, party, permission)
    require(party.data.get('verification') == 'VERIFIED' and not party.data.get('suspended'), 'A verified active account is required', 403)
    data = deepcopy(row.data)
    signature = hashlib.sha256(json.dumps(payload.model_dump(mode='json',exclude={'revision','routeTokens'}), sort_keys=True).encode()).hexdigest()
    prior = next((event for event in data.get('commands', []) if event['requestId'] == payload.requestId), None)
    if prior:
        require(prior['signature'] == signature and prior['byUserId'] == party.id, 'This request was already used for a different change', 409)
        return render(db, party, row)
    require(payload.revision == data['revision'], 'The shared journey changed. Refresh before continuing.', 409)
    reason = payload.reason.strip()
    require(len(reason) >= 3, 'Enter a reason with at least three characters', 422)
    agreement = db.get(SharedLoadAgreement, row.agreement_id)
    owned = {s['id'] for s in agreement.data['shipments'] if admin or carrier or driver or s['organisationId'] == org}
    targets = {payload.loadId} if payload.loadId else {item['loadId'] for item in data['allocations'] if item['loadId'] in owned and item['status'] != 'CANCELLED'}
    require(targets and targets <= owned, 'Shipment not found', 404)
    if operation in {'CANCEL_SHIPMENT', 'CANCEL_JOURNEY'}:
        require(not driver, 'Drivers can report an issue but cannot cancel the contract', 403)
        require(row.status in {'NEEDS_DRIVER', 'OFFERED', 'READY', 'DECLINED'} and not any(item.get('pickupProof') for item in data['allocations']), 'The journey has departed or cargo has been collected. Report an issue instead.', 409)
        if operation == 'CANCEL_JOURNEY':
            require(admin or carrier, 'Customers can cancel only their own shipment', 403)
            targets = {item['loadId'] for item in data['allocations'] if item['status'] != 'CANCELLED'}
        else:
            require(payload.loadId, 'Choose a shipment to cancel', 422)
        require(all(item['status'] == 'SCHEDULED' for item in data['allocations'] if item['loadId'] in targets), 'Only uncollected shipments can be cancelled', 409)
        data['allocations'] = [{**item, 'status': 'CANCELLED', 'cancelReason': reason, 'cancelledAt': iso()} if item['loadId'] in targets else item for item in data['allocations']]
        data['stops'] = [{**stop, 'status': 'SKIPPED'} if stop['loadId'] in targets else stop for stop in data['stops']]
        for load_id in targets:
            load = needed(db, 'loads', load_id)
            # A carrier releases its commitment; it cannot delete a customer's demand.
            repost = carrier and not admin or payload.repost
            put(db, 'loads', {**load.data, 'status': 'POSTED' if repost else 'CANCELLED'})
        recalculate(data)
        remaining = [item for item in data['allocations'] if item['status'] != 'CANCELLED']
        if remaining:
            data['routeNeedsReview'] = True
            row.status = 'NEEDS_DRIVER'
            # An existing driver must explicitly accept the changed job.
            notify(db, row, {s['id'] for s in agreement.data['shipments']}, 'Shared route changed — new driver offer required')
            row.driver_id = None; data['driverName'] = None
        else:
            row.status = 'CANCELLED'; agreement.status = 'CANCELLED'; data['cancelledAt'] = iso(); data['routeNeedsReview'] = False
            truck = needed(db, 'trucks', agreement.truck_id)
            available = truck.data.get('alwaysAvailable') or dt(truck.data['availableTo']) >= now()
            put(db, 'trucks', {**truck.data, 'status': 'AVAILABLE' if available else 'OFFLINE'})
    elif operation == 'REPORT':
        require(row.status != 'CANCELLED', 'This journey is cancelled', 409)
        require(payload.kind, 'Choose the type of issue', 422)
        require(not any(item['status'] == 'CANCELLED' and item['loadId'] in targets for item in data['allocations']), 'Cancelled shipments cannot receive new operational issues', 409)
        incident = {'id': new_id('SX'), 'kind': payload.kind, 'loadIds': sorted(targets), 'reason': reason, 'status': 'OPEN', 'reportedAt': iso(), 'reportedById': party.id}
        data['exceptions'] = [*data.get('exceptions', []), incident]
        for reviewer in db.scalars(select(Party).where(Party.data['role'].as_string().in_(['ADMIN','system_super_user']))):
            if not reviewer.data.get('suspended'):
                notify_user(db,reviewer.id,title='Shared shipment needs operational review',detail='An issue is open in Operations Control. Review it before allowing the journey or payout to resume.',subject_type='SHARED_JOURNEY',subject_id=row.id)
        if row.status not in TERMINAL and row.status != 'EXCEPTION':
            data['statusBeforeException'] = row.status; row.status = 'EXCEPTION'
    elif operation == 'RESOLVE':
        require(admin, 'A platform operations administrator must resolve the issue', 403)
        incident = next((item for item in data.get('exceptions', []) if item['id'] == payload.exceptionId), None)
        require(incident and incident['status'] == 'OPEN', 'Open issue not found', 409)
        incident.update(status='RESOLVED', resolution=reason, resolvedAt=iso(), resolvedById=party.id)
        targets = set(incident['loadIds'])
        if not open_issues(data) and row.status == 'EXCEPTION':
            row.status = data.pop('statusBeforeException', 'IN_PROGRESS')
    else:
        require(operation == 'VALIDATE_ROUTE' and (admin or carrier), 'Transporter access required', 403)
        validate_routes(db, row, data, payload)
    data['revision'] += 1
    data['commands'] = [*data.get('commands', []), {'requestId': payload.requestId, 'signature': signature, 'byUserId': party.id}]
    data['events'] = [*data['events'], {'event': operation, 'at': iso()}]
    row.data = data
    sync_holds(db, row, data)
    notify(db, row, targets, {'REPORT': 'Shared shipment issue reported', 'RESOLVE': 'Shared shipment issue resolved', 'VALIDATE_ROUTE': 'Remaining shared route validated'}.get(operation, 'Shared shipment cancellation recorded'))
    audit(db, party, 'SHARED_' + operation, 'SHARED_LOAD', row.agreement_id, 'Shared shipment lifecycle updated')
    db.flush()
    return render(db, party, row)
