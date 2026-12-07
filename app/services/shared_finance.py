"""Shipment-level billing snapshots and auditable manual settlement records."""
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy import select
from app.api.deps import is_admin
from app.core.config import settings
from app.core.errors import require
from app.core.security import iso, new_id, now
from app.db.models import SharedInvoice, SharedJourney, SharedLoadAgreement, Organisation
from app.services.domain import audit, lock_domain


def money(value):
    return Decimal(str(value)).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)


def issue(db, journey, load_id, *, allocations=None):
    """Called in the delivery transaction, under the domain lock. Retry-safe."""
    existing = db.scalar(select(SharedInvoice).where(SharedInvoice.journey_id == journey.id, SharedInvoice.load_id == load_id))
    if existing:
        return existing
    allocation = next(item for item in (allocations if allocations is not None else journey.data['allocations']) if item['loadId'] == load_id)
    require(allocation['status'] == 'DELIVERED' and allocation.get('deliveryProof') and allocation.get('pickupProof'), 'Complete both handovers before billing', 409)
    agreement = db.get(SharedLoadAgreement, journey.agreement_id)
    shipment = next(item for item in agreement.data['shipments'] if item['id'] == load_id)
    rate = shipment['rate']
    amount = money(rate['amount'])
    require(amount > 0, 'An agreed positive shipment rate is required', 409)
    subtotal = amount if rate['vat'] == 'excl' else money(amount / Decimal('1.15'))
    vat = money(subtotal * Decimal('0.15')) if rate['vat'] == 'excl' else amount - subtotal
    total = subtotal + vat
    fee_rate = Decimal(str(settings.platform_commission_rate))
    require(0 <= fee_rate <= 1, 'The platform fee configuration needs review', 409)
    fee = money(subtotal * fee_rate)
    ident = new_id('SI')
    issued = now()
    row = SharedInvoice(id=ident, journey_id=journey.id, load_id=load_id,
        customer_id=shipment['organisationId'], supplier_id=journey.supplier_id, status='ISSUED', data={
            'invoiceNumber': f'TAMP-SH-{issued:%Y%m%d}-{ident[3:].upper()}',
            'agreementId': agreement.id, 'termsHash': agreement.data['termsHash'],
            'customerName': db.get(Organisation, shipment['organisationId']).name,
            'supplierName': db.get(Organisation, journey.supplier_id).name,
            'waybillNumber': allocation['waybillNumber'], 'currency': 'ZAR',
            'origin': shipment['origin']['label'], 'destination': shipment['destination']['label'],
            'agreedRate': rate, 'subtotal': float(subtotal), 'vatRate': 0.15,
            'vatAmount': float(vat), 'total': float(total), 'platformFeeRate': float(fee_rate),
            'platformFee': float(fee), 'carrierPayout': float(total - fee),
            'issuedAt': issued.isoformat(), 'dueAt': (issued + timedelta(days=settings.invoice_due_days)).isoformat(),
            'deliveryProofId': allocation['deliveryProof']['id'], 'paidAt': None, 'paidOutAt': None,
            'holdReason': None, 'exceptionHolds': [{'id': item['id'], 'kind': item['kind']} for item in journey.data.get('exceptions', []) if item['status']=='OPEN' and load_id in item['loadIds']], 'events': [{'id': new_id('SE'), 'action': 'ISSUED', 'at': iso()}]})
    db.add(row)
    db.flush()
    from app.services.notifications import notify_organisation
    # Finance visibility is organisation-scoped; driver roles never receive amounts.
    for org, roles in ((row.customer_id, ['ROLE-FREIGHT-OWNER', 'ROLE-CARGO-OPERATOR']), (row.supplier_id, ['ROLE-TRANSPORTER'])):
        notify_organisation(db, org, role_ids=set(roles), title='Shared shipment invoice issued', detail=row.data['invoiceNumber'], subject_type='SHARED_INVOICE', subject_id=row.id)
    return row


def render(row, party, org):
    admin = is_admin(party)
    require(admin or (party.data['role'] != 'DRIVER' and org in (row.customer_id, row.supplier_id)), 'Invoice not found', 404)
    data = dict(row.data)
    if not admin:
        # Internal reconciliation notes and settlement references remain admin-only.
        data['events'] = [{'action': event['action'], 'at': event['at']} for event in data['events']]
    if not admin and org != row.supplier_id:
        for key in ('platformFeeRate', 'platformFee', 'carrierPayout', 'paidOutAt'):
            data.pop(key, None)
    return {**data, 'id': row.id, 'journeyId': row.journey_id, 'loadId': row.load_id,
            'customerId': row.customer_id, 'supplierId': row.supplier_id, 'status': row.status}


def listing(db, party):
    org = db.info.get('active_organisation_id')
    require(party.data['role'] != 'DRIVER', 'Finance access is not available for this role', 403)
    query = select(SharedInvoice)
    if not is_admin(party):
        require(org, 'Choose an organisation first', 403)
        query = query.where((SharedInvoice.customer_id == org) | (SharedInvoice.supplier_id == org))
    return [render(row, party, org) for row in db.scalars(query.order_by(SharedInvoice.id.desc()))]


def action(db, party, ident, payload):
    require(is_admin(party), 'Only platform finance administrators can record settlement', 403)
    lock_domain(db)
    row = db.get(SharedInvoice, ident)
    require(row, 'Invoice not found', 404)
    data = dict(row.data)
    reference = payload.reference.strip()
    require(len(reference) >= 3, 'Enter a payment or reconciliation reference', 422)
    prior = next((event for event in data['events'] if event.get('requestId') == payload.requestId), None)
    if prior:
        require(prior['action'] == payload.action and prior['reference'] == reference and prior.get('note') == payload.note, 'This request was already used for a different action', 409)
        return render(row, party, db.info.get('active_organisation_id'))
    operation = payload.action
    from app.services.shared_exceptions import open_issues
    journey=db.get(SharedJourney,row.journey_id)
    if operation == 'RECORD_PAYMENT':
        require(row.status == 'ISSUED', 'Only an unpaid issued invoice can be marked paid', 409)
        row.status = 'PAID'; data['paidAt'] = iso()
    elif operation == 'RELEASE_PAYOUT':
        require(row.status == 'PAID' and not data.get('holdReason') and not open_issues(journey.data,row.load_id), 'Payment must be recorded and all settlement holds cleared first', 409)
        row.status = 'SETTLED'; data['paidOutAt'] = iso()
    elif operation == 'VOID':
        require(row.status == 'ISSUED', 'Paid invoices cannot be voided; reconcile them separately', 409)
        row.status = 'VOID'
    elif operation == 'HOLD':
        require(row.status in ('ISSUED', 'PAID') and not data.get('holdReason'), 'Only an unsettled invoice can be placed on hold', 409)
        require(payload.note and payload.note.strip(), 'Explain why settlement is on hold', 422)
        data['holdReason'] = payload.note.strip()
    else:
        require(operation == 'RELEASE_HOLD' and data.get('holdReason'), 'No settlement hold to release', 409)
        data['holdReason'] = None
    data['events'] = [*data['events'], {'id': new_id('SE'), 'action': operation, 'at': iso(), 'requestId': payload.requestId,
        'reference': reference, 'note': payload.note, 'recordedById': party.id}]
    row.data = data
    audit(db, party, 'SHARED_INVOICE_' + operation, 'SHARED_LOAD', data['agreementId'], f'{data["invoiceNumber"]}: {reference}')
    db.flush()
    return render(row, party, db.info.get('active_organisation_id'))
