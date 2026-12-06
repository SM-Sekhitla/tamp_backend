from types import SimpleNamespace
from sqlalchemy import select
from app.db.models import SharedJourney, SharedInvoice, MODELS, OrganisationMembership
from app.services.records import needed
from app.services.maps import _route_token
from .conftest import login, db_call
from .test_shared_agreements import setup, respond


def ready(client,accounts):
    record,_=setup(client,accounts)
    login(client,'owner');assert respond(client,record).status_code==200
    login(client,'other');assert respond(client,record).json()['status']=='AGREED'
    login(client,'carrier')
    return record


def tokens(record,provider='valhalla'):
    def create(db):
        from app.db.models import SharedLoadAgreement
        row=db.get(SharedLoadAgreement,record['id']);place=needed(db,'trucks',row.truck_id).data['currentLocation'];values=[]
        for stop in row.data['plan']['stops']:
            dest=stop['place'];same=place['lat']==dest['lat'] and place['lng']==dest['lng']
            route={'provider':provider,'distanceKm':0 if same else 10,'durationMin':0 if same else 10,'geometry':{'type':'LineString','coordinates':[[place['lng'],place['lat']],[dest['lng'],dest['lat']]]}}
            values.append(_route_token(route,SimpleNamespace(**place),SimpleNamespace(**dest))[0]);place=dest
        return values
    return db_call(create)


def activate(client,record,provider='valhalla'):
    return client.post(f"/api/v1/shared-loads/agreements/{record['id']}/activate",json={'termsHash':record['termsHash'],'routeTokens':tokens(record,provider)})


def test_independent_pickup_delivery_and_one_journey(client,accounts):
    record=ready(client,accounts)
    failed=activate(client,record,'estimated');assert failed.status_code==409,failed.text
    result=activate(client,record);assert result.status_code==200,result.text
    journey=result.json();assert journey['status']=='NEEDS_DRIVER'
    assert activate(client,record).json()['id']==journey['id']
    result=client.post(f"/api/v1/shared-journeys/{journey['id']}/assign",json={'driverId':accounts['driver']['id']})
    assert result.status_code==200,result.text
    def primary(db):
        row=db.get(SharedJourney,journey['id'])
        for member in db.scalars(select(OrganisationMembership).where(OrganisationMembership.user_id==accounts['driver']['id'])):
            member.is_primary=member.organisation_id==row.supplier_id
    db_call(primary)
    login(client,'driver')
    assert len(client.get('/api/v1/shared-journeys').json())==1
    def action(action,**kw):
        nonlocal journey
        response=client.post(f"/api/v1/shared-journeys/{journey['id']}/action",json={'action':action,'revision':journey['revision'],**kw})
        assert response.status_code==200,response.text
        journey=response.json();return response
    action('ACCEPT');action('START')
    for index in range(4):
        stop=journey['stops'][index];point=stop['place'];old_revision=journey['revision']
        action('COMPLETE_STOP',recipientName='Test contact',lat=point['lat'],lng=point['lng'],accuracyM=10)
        retry=client.post(f"/api/v1/shared-journeys/{journey['id']}/action",json={'action':'COMPLETE_STOP','revision':old_revision,'recipientName':'Test contact','lat':point['lat'],'lng':point['lng'],'accuracyM':10})
        assert retry.status_code==200 and retry.json()['nextStop']==index+1
        count=db_call(lambda db:len(list(db.scalars(select(SharedInvoice)))))
        assert count==sum(item['status']=='DELIVERED' for item in journey['allocations'])
        assert all('invoiceId' not in item for item in journey['allocations'])
        if index==2:
            assert journey['status']=='IN_PROGRESS'
            assert sum(load['status']=='DELIVERED' for load in journey['allocations'])==1
            def state(db):return [needed(db,'loads',ident).data['status'] for ident in ('LD-shared-0','LD-shared-1')]
            assert sorted(db_call(state))==['COMPLETED','CONFIRMED']
    assert journey['status']=='COMPLETED' and journey['progressPct']==100
    assert all(load['pickupProof'] and load['deliveryProof'] for load in journey['allocations'])
    login(client,'owner');own=client.get('/api/v1/shared-journeys').json()[0]
    assert len(own['allocations'])==1 and own['allocations'][0]['progressPct']==100
    assert sum(s.get('sharedStop',False) for s in own['stops'])==2
    login(client,'outsider');assert client.get('/api/v1/shared-journeys').json()==[]


def test_driver_cannot_skip_or_record_remote_proof(client,accounts):
    record=ready(client,accounts);journey=activate(client,record).json()
    assert client.post(f"/api/v1/shared-journeys/{journey['id']}/action",json={'action':'START','revision':0}).status_code==403
    assert client.post(f"/api/v1/shared-journeys/{journey['id']}/assign",json={'driverId':accounts['owner']['id']}).status_code==409
