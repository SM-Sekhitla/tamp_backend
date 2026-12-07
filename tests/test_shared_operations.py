from datetime import timedelta
from sqlalchemy import select
from app.core.security import now, iso
from app.db.models import SharedJourney, SharedLoadAgreement, Party, MODELS
from .conftest import db_call, login
from .test_shared_journeys import ready, activate
from .test_shared_finance import delivered_fixture
from .test_shared_exceptions import driver_ready, action


def rate(client, ident, load='LD-shared-0', company=5, driver=4, comment='Careful delivery'):
    return client.post(f'/api/v1/shared-journeys/{ident}/rating', json={'loadId':load, 'companyStars':company, 'driverStars':driver, 'comment':comment})


def delivered(client, accounts):
    job = delivered_fixture(client, accounts)
    def assign(db):
        row = db.get(SharedJourney, job['id']); row.driver_id = accounts['driver']['id']
    db_call(assign)
    return job


def test_feedback_is_explicit_owned_delivered_immutable_and_contributes_to_reputation(client, accounts):
    job = delivered(client, accounts)
    login(client, 'owner')
    response = rate(client, job['id'])
    assert response.status_code == 200, response.text
    own = response.json()['allocations'][0]
    assert own['rating']['companyStars'] == 5 and own['rating']['driverStars'] == 4
    assert not own['canRate'] and 'byUserId' not in own['rating']
    assert rate(client, job['id']).status_code == 200
    assert rate(client, job['id'], driver=3).status_code == 409
    assert rate(client, job['id'], load='LD-shared-1').status_code == 404
    assert db_call(lambda db: db.get(Party, accounts['driver']['id']).data['ratingCount']) == 1
    assert db_call(lambda db: db.get(Party, accounts['carrier']['id']).data['ratingCount']) == 1
    login(client, 'other')
    assert client.get('/api/v1/shared-journeys').json()[0]['allocations'][0].get('rating') is None
    assert rate(client, job['id'], load='LD-shared-1', driver=5).status_code == 200
    assert db_call(lambda db: db.get(Party, accounts['driver']['id']).data['ratingCount']) == 2
    login(client, 'carrier')
    assert rate(client, job['id']).status_code in (403,404)
    login(client, 'outsider')
    assert rate(client, job['id']).status_code in (403,404)


def test_feedback_cannot_be_added_before_delivery_or_outside_star_range(client, accounts):
    job = activate(client, ready(client, accounts)).json()
    login(client, 'owner')
    assert rate(client, job['id']).status_code == 409
    assert rate(client, job['id'], company=6).status_code == 400
    assert rate(client, job['id'], driver=0).status_code == 400
    assert rate(client, job['id'], driver=True).status_code == 400


def test_tracking_hides_other_stops_marks_stale_and_ends_after_own_delivery(client, accounts):
    job = activate(client, ready(client, accounts)).json()
    job = driver_ready(client, accounts, job, start=True)
    response = action(client, job, 'POSITION', lat=-25.7, lng=28.2, accuracyM=5)
    assert response.status_code == 200
    login(client, 'owner')
    own = client.get('/api/v1/shared-journeys').json()[0]
    assert set(own['tracking']) == {'LD-shared-0'}
    assert own['tracking']['LD-shared-0']['locationStatus'] == 'LIVE'
    assert own['tracking']['LD-shared-0']['deliveryEta']
    assert all('place' not in s for s in own['stops'] if s.get('sharedStop'))
    def stale(db):
        row=db.get(SharedJourney,job['id'])
        row.data={**row.data, 'livePosition':{**row.data['livePosition'], 'at':(now()-timedelta(minutes=3)).isoformat()}}
    db_call(stale)
    assert client.get('/api/v1/shared-journeys').json()[0]['tracking']['LD-shared-0']['locationStatus'] == 'STALE'
    def complete_own(db):
        row=db.get(SharedJourney,job['id'])
        row.data={**row.data,'allocations':[{**a,'status':'DELIVERED'} if a['loadId']=='LD-shared-0' else a for a in row.data['allocations']]}
    db_call(complete_own)
    own=client.get('/api/v1/shared-journeys').json()[0]
    assert 'livePosition' not in own
    assert own['tracking']['LD-shared-0']['locationStatus'] == 'ENDED'


def test_milestones_and_delay_alerts_are_company_scoped_and_deduplicated(client, accounts):
    job=activate(client,ready(client,accounts)).json()
    job=driver_ready(client,accounts,job,start=True)
    stop=job['stops'][0]
    response=action(client,job,'COMPLETE_STOP',recipientName='Collection contact',lat=stop['place']['lat'],lng=stop['place']['lng'],accuracyM=5)
    assert response.status_code==200,response.text
    def notices(db, user, title):
        person=db.scalar(select(Party).where(Party.email==f'{user}@example.com'))
        return [r.data for r in db.scalars(select(MODELS['notifications']).where(MODELS['notifications'].owner_id==person.id)) if r.data['title']==title]
    assert db_call(lambda db:len(notices(db,'owner','Shared shipment collected')))==1
    assert db_call(lambda db:len(notices(db,'other','Shared shipment collected')))==0
    job=response.json()
    def late(db):
        row=db.get(SharedJourney,job['id'])
        row.data={**row.data,'stops':[{**s,'arrivalAt':(now()-timedelta(minutes=30)).isoformat()} if s['loadId']=='LD-shared-0' and s['status']=='PENDING' else s for s in row.data['stops']]}
    db_call(late)
    for _ in range(2):
        assert action(client,job,'POSITION',lat=-25.7,lng=28.2,accuracyM=5).status_code==200
    assert db_call(lambda db:len(notices(db,'owner','Shared shipment delayed')))==1
    assert db_call(lambda db:len(notices(db,'other','Shared shipment delayed')))==0
    assert db_call(lambda db:len(notices(db,'outsider','Shared shipment delayed')))==0


def test_reputation_combines_ordinary_freight_and_shared_feedback(client, accounts):
    from app.services.shared_operations import reputation
    job = delivered(client, accounts)
    login(client, 'owner')
    assert rate(client, job['id']).status_code == 200
    def ordinary_feedback(db):
        agreement = db.get(SharedLoadAgreement, job['agreementId'])
        for index, stars in enumerate((3, 5)):
            db.add(MODELS['matches'](id=f'MT-summary-{index}', load_id='LD-shared-0', truck_id=agreement.truck_id, data={}))
            db.flush()
            db.add(MODELS['trips'](id=f'TP-summary-{index}', match_id=f'MT-summary-{index}', data={}))
            db.flush()
            db.add(MODELS['ratings'](id=f'RT-summary-{index}', trip_id=f'TP-summary-{index}', owner_id=accounts['owner']['id'], data={
                'rateeId': accounts['carrier']['id'], 'driverId': accounts['driver']['id'], 'stars': stars}))
        db.flush()
        for key in ('carrier', 'driver'):
            reputation(db, accounts[key]['id'])
        return [dict(db.get(Party, accounts[key]['id']).data) for key in ('carrier', 'driver')]
    carrier, driver = db_call(ordinary_feedback)
    assert carrier['ratingCount'] == driver['ratingCount'] == 3
    assert carrier['ratingAvg'] == 4.3
    assert driver['ratingAvg'] == 4.0
