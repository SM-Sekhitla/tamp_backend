"""Shipment-scoped tracking, milestone alerts and explicit delivery feedback."""
from datetime import timedelta
from sqlalchemy import select
from app.core.errors import require
from app.core.security import now, iso
from app.db.models import SharedJourney, SharedLoadAgreement, Party, MODELS
from app.services.matching import dt
from app.services.domain import lock_domain, audit
from app.services.notifications import notify_organisation, notify_user
from app.services.rbac import require_permission


def tracking(row, visible_ids):
    """Schedule-based ETA, never represented as live traffic or road rerouting."""
    data = row.data
    position = data.get('livePosition')
    fresh = bool(position and (now() - dt(position['at'])).total_seconds() <= 120)
    active = row.status in {'IN_PROGRESS', 'EXCEPTION'}
    result = {}
    # Accumulate remaining validated leg durations, including other customers'
    # handling time, without returning their locations or identifiers.
    clock = now()
    route_index = 0
    remaining_route_layout = len(data.get('routes', [])) == sum(s['status'] != 'SKIPPED' for s in data['stops'])
    for index, stop in enumerate(data['stops']):
        route_slot = route_index if remaining_route_layout else index
        if stop['status'] != 'SKIPPED':
            route_index += 1
        if stop['status'] != 'PENDING':
            continue
        routes = data.get('routes', [])
        duration = routes[route_slot].get('durationMin', 0) if route_slot < len(routes) else 0
        clock = max(clock + timedelta(minutes=duration), dt(stop['arrivalAt']))
        if stop['loadId'] in visible_ids:
            result.setdefault(stop['loadId'], {})['pickupEta' if stop['kind'] == 'PICKUP' else 'deliveryEta'] = clock.isoformat()
            delay = max(0, round((clock - dt(stop['arrivalAt'])).total_seconds() / 60))
            result[stop['loadId']]['delayMinutes'] = max(delay, result[stop['loadId']].get('delayMinutes', 0))
        clock += timedelta(minutes=15)
    for allocation in data['allocations']:
        if allocation['loadId'] not in visible_ids:
            continue
        item = result.setdefault(allocation['loadId'], {})
        item.update(etaBasis='Validated route schedule; excludes live traffic', paused=row.status == 'EXCEPTION',
                    locationStatus='LIVE' if active and fresh else 'STALE' if active and position else 'UNAVAILABLE')
        if allocation['status'] in {'DELIVERED', 'CANCELLED'}:
            item.clear(); item.update(locationStatus='ENDED', etaBasis='Shipment tracking has ended', delayMinutes=0, paused=False)
    return result


def milestone(db, row, load_ids, title, detail):
    agreement = db.get(SharedLoadAgreement, row.agreement_id)
    for org in {s['organisationId'] for s in agreement.data['shipments'] if s['id'] in load_ids}:
        notify_organisation(db, org, title=title, detail=detail, subject_type='SHARED_LOAD', subject_id=row.agreement_id,
                            role_ids={'ROLE-FREIGHT-OWNER', 'ROLE-CARGO-OPERATOR'})
    notify_organisation(db, row.supplier_id, title=title, detail=detail, subject_type='SHARED_JOURNEY', subject_id=row.id,
                        role_ids={'ROLE-TRANSPORTER', 'ROLE-DISPATCHER'})


def delay_alerts(db, row, data):
    """One alert per pending shipment; no notifications for every GPS reading."""
    sent = list(data.get('delayAlerts', []))
    late = {s['loadId'] for s in data['stops'] if s['status'] == 'PENDING' and now() > dt(s['arrivalAt']) + timedelta(minutes=15)}
    for ident in sorted(late - set(sent)):
        allocation = next(a for a in data['allocations'] if a['loadId'] == ident)
        milestone(db, row, {ident}, 'Shared shipment delayed', f"Waybill {allocation['waybillNumber']} is over 15 minutes behind its agreed stop schedule. Review tracking or contact operations.")
        sent.append(ident)
    return {**data, 'delayAlerts': sent}


def reputation(db, party_id):
    """Keep existing freight ratings and shared-delivery feedback in one summary."""
    values = []
    for record in db.scalars(select(MODELS['ratings'])):
        item = record.data
        if party_id in {item.get('rateeId'), item.get('driverId')}:
            values.append(item['stars'])
    for row in db.scalars(select(SharedJourney)):
        for item in row.data['allocations']:
            feedback = item.get('rating')
            if feedback:
                if feedback.get('carrierId') == party_id:
                    values.append(feedback['companyStars'])
                elif feedback.get('driverId') == party_id:
                    values.append(feedback['driverStars'])
    target = db.get(Party, party_id)
    if target:
        target.data = {**target.data, 'ratingCount': len(values), 'ratingAvg': round(sum(values) / len(values), 1) if len(values) >= 3 else None}


def rate(db, party, ident, payload):
    lock_domain(db)
    require_permission(db, party, 'matches.manage')
    row = db.get(SharedJourney, ident)
    require(row, 'Shipment not found', 404)
    agreement = db.get(SharedLoadAgreement, row.agreement_id)
    org = db.info.get('active_organisation_id')
    shipment = next((s for s in agreement.data['shipments'] if s['id'] == payload.loadId and s['organisationId'] == org), None)
    require(party.data.get('role') == 'FREIGHT_OWNER' and shipment, 'Shipment not found', 404)
    require(party.data.get('verification') == 'VERIFIED' and not party.data.get('suspended'), 'Verified active account required', 403)
    allocation = next(a for a in row.data['allocations'] if a['loadId'] == payload.loadId)
    require(allocation['status'] == 'DELIVERED', 'You can rate this shipment after delivery', 409)
    existing = allocation.get('rating')
    if existing:
        require(existing['companyStars'] == payload.companyStars and existing['driverStars'] == payload.driverStars and existing['comment'] == payload.comment.strip(), 'This shipment already has submitted feedback', 409)
        from app.services.shared_journeys import render
        return render(db, party, row)
    truck = db.get(MODELS['trucks'], agreement.truck_id)
    require(row.driver_id and truck, 'Delivery details are unavailable', 409)
    feedback = {'companyStars': payload.companyStars, 'driverStars': payload.driverStars, 'comment': payload.comment.strip(),
                'at': iso(), 'byUserId': party.id, 'driverId': row.driver_id, 'carrierId': truck.data['transporterId']}
    row.data = {**row.data, 'allocations': [{**a, 'rating': feedback} if a['loadId'] == payload.loadId else a for a in row.data['allocations']]}
    db.flush()
    for party_id in {row.driver_id, truck.data['transporterId']}:
        reputation(db, party_id)
    notify_user(db, row.driver_id, title='Shared delivery rated', detail=f"Waybill {allocation['waybillNumber']}: {payload.driverStars}/5 driver rating.", subject_type='SHARED_JOURNEY', subject_id=row.id, organisation_id=row.supplier_id)
    audit(db, party, 'SHARED_DELIVERY_RATED', 'SHARED_LOAD', agreement.id, f"Feedback submitted for {allocation['waybillNumber']}")
    from app.services.shared_journeys import render
    return render(db, party, row)
