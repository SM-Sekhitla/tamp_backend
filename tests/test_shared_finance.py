from decimal import Decimal
from uuid import uuid4
from sqlalchemy import select
from app.db.models import SharedInvoice, SharedJourney, SharedLoadAgreement
from app.core.security import iso
from .conftest import db_call, login
from .test_shared_journeys import ready, activate


def delivered_fixture(client, accounts):
    """Persist completed handovers from an earlier deployment for reconciliation."""
    agreement = ready(client, accounts)
    result = activate(client, agreement)
    assert result.status_code == 200, result.text
    journey = result.json()
    def deliver(db):
        row = db.get(SharedJourney, journey['id'])
        data = dict(row.data)
        data['allocations'] = [{**item, 'status': 'DELIVERED', 'progressPct': 100,
            'pickupProof': {'id': 'PICK-' + item['loadId'], 'at': iso()},
            'deliveryProof': {'id': 'DROP-' + item['loadId'], 'at': iso()}} for item in data['allocations']]
        row.data = data
        row.status = 'COMPLETED'
    db_call(deliver)
    return journey


def command(client, invoice, operation, reference='BANK-TEST-001', note=None, request_id=None):
    return client.post(f"/api/v1/shared-finance/{invoice['id']}/action", json={
        'action': operation, 'reference': reference, 'note': note, 'requestId': request_id or str(uuid4())})


def test_issue_privacy_prices_and_reconcile_idempotence(client, accounts):
    journey = delivered_fixture(client, accounts)
    assert client.post('/api/v1/shared-finance/reconcile', json={}).status_code == 403
    login(client, 'admin')
    assert client.post('/api/v1/shared-finance/reconcile', json={}).json() == {'created': 2}
    assert client.post('/api/v1/shared-finance/reconcile', json={}).json() == {'created': 0}
    invoices = client.get('/api/v1/shared-finance').json()
    assert len(invoices) == 2
    assert {i['total'] for i in invoices} == {1200, 900}
    assert len({i['invoiceNumber'] for i in invoices}) == 2
    for invoice in invoices:
        assert Decimal(str(invoice['subtotal'])) + Decimal(str(invoice['vatAmount'])) == Decimal(str(invoice['total']))
        assert Decimal(str(invoice['total'])) - Decimal(str(invoice['platformFee'])) == Decimal(str(invoice['carrierPayout']))
        assert invoice['journeyId'] == journey['id'] and invoice['deliveryProofId']
    login(client, 'owner')
    own = client.get('/api/v1/shared-finance').json()
    assert len(own) == 1 and own[0]['total'] == 1200
    assert 'platformFee' not in own[0] and 'carrierPayout' not in own[0]
    assert command(client, own[0], 'RECORD_PAYMENT').status_code == 403
    login(client, 'other')
    assert [i['total'] for i in client.get('/api/v1/shared-finance').json()] == [900]
    login(client, 'outsider')
    assert client.get('/api/v1/shared-finance').json() == []
    login(client, 'driver')
    assert client.get('/api/v1/shared-finance').status_code == 403
    login(client, 'carrier')
    carrier = client.get('/api/v1/shared-finance').json()
    assert len(carrier) == 2 and all('carrierPayout' in i for i in carrier)
    # Invoice snapshots must not follow edits to the agreement after issue.
    def mutate(db):
        row = db.get(SharedLoadAgreement, journey['agreementId'])
        row.data = {**row.data, 'shipments': [{**s, 'rate': {**s['rate'], 'amount': 99}} for s in row.data['shipments']]}
    db_call(mutate)
    assert {i['total'] for i in client.get('/api/v1/shared-finance').json()} == {1200, 900}


def test_manual_settlement_holds_retry_and_independent_void(client, accounts):
    delivered_fixture(client, accounts)
    login(client, 'admin')
    assert client.post('/api/v1/shared-finance/reconcile', json={}).status_code == 200
    first, second = client.get('/api/v1/shared-finance').json()
    assert command(client, first, 'RELEASE_PAYOUT').status_code == 409
    assert command(client, first, 'HOLD').status_code == 422
    assert command(client, first, 'HOLD', note='Handover query under review').status_code == 200
    request_id = str(uuid4())
    paid = command(client, first, 'RECORD_PAYMENT', request_id=request_id)
    assert paid.status_code == 200 and paid.json()['status'] == 'PAID'
    assert command(client, first, 'RECORD_PAYMENT', request_id=request_id).json() == paid.json()
    assert command(client, first, 'RECORD_PAYMENT', reference='DIFFERENT', request_id=request_id).status_code == 409
    assert command(client, first, 'RELEASE_PAYOUT').status_code == 409
    assert command(client, first, 'VOID').status_code == 409
    assert command(client, first, 'RELEASE_HOLD').status_code == 200
    settled = command(client, first, 'RELEASE_PAYOUT')
    assert settled.status_code == 200 and settled.json()['status'] == 'SETTLED'
    assert command(client, first, 'RELEASE_PAYOUT').status_code == 409
    assert command(client, second, 'VOID').json()['status'] == 'VOID'
    assert command(client, second, 'RECORD_PAYMENT').status_code == 409
    rows = client.get('/api/v1/shared-finance').json()
    assert {i['status'] for i in rows} == {'SETTLED', 'VOID'}
    login(client, 'carrier')
    assert all('reference' not in e and 'note' not in e for i in client.get('/api/v1/shared-finance').json() for e in i['events'])


def test_no_early_invoice_missing_proof_rolls_back_and_rounding(client, accounts):
    record = ready(client, accounts)
    journey = activate(client, record).json()
    login(client, 'admin')
    assert client.post('/api/v1/shared-finance/reconcile', json={}).json()['created'] == 0
    def delivered_without_proof(db):
        row = db.get(SharedJourney, journey['id'])
        row.data = {**row.data, 'allocations': [{**item, 'status': 'DELIVERED'} for item in row.data['allocations']]}
    db_call(delivered_without_proof)
    assert client.post('/api/v1/shared-finance/reconcile', json={}).status_code == 409
    assert db_call(lambda db:len(list(db.scalars(select(SharedInvoice))))) == 0
    def proofs_and_cents(db):
        row = db.get(SharedJourney, journey['id'])
        row.data = {**row.data, 'allocations': [{**item, 'pickupProof': {'id': 'P-' + item['loadId']}, 'deliveryProof': {'id': 'D-' + item['loadId']}} for item in row.data['allocations']]}
        agreement = db.get(SharedLoadAgreement, row.agreement_id)
        agreement.data = {**agreement.data, 'shipments': [{**item, 'rate': {'amount': 1.01, 'currency': 'ZAR', 'vat': 'incl'}} for item in agreement.data['shipments']]}
    db_call(proofs_and_cents)
    assert client.post('/api/v1/shared-finance/reconcile', json={}).json()['created'] == 2
    for invoice in client.get('/api/v1/shared-finance').json():
        assert (invoice['subtotal'], invoice['vatAmount'], invoice['total']) == (0.88, 0.13, 1.01)
