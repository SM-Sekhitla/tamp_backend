from datetime import timedelta
from .conftest import db_call, login
from .test_workflow import fixtures
from app.core.security import now
from app.services.records import put


def seed_shared(accounts):
    def seed(db):
        from app.controllers.auth import create_party
        outsider = create_party(db, "outsider@example.com", "Testing-password-123", "TRANSPORTER", "Other transporter", "Other company")
        outsider.data = {**outsider.data, "verification": "VERIFIED"}
        load, truck, _ = fixtures(accounts)
        p = {'lat':-25.7,'lng':28.2,'label':'Test pickup','province':'GP'}
        put(db,'vehicles',{'id':'VH-shared','ownerId':accounts['carrier']['id'],'registration':truck['registration'],'verification':'VERIFIED'},accounts['carrier']['id'])
        truck['vehicleId']='VH-shared'
        truck['preferredLanes']=[{'origin':p['label'],'destination':'Test delivery'}]
        truck.update(status='AVAILABLE',allowLoadSharing=True,volumeCapacityM3=60,
            payloadCapacityKg=30000,currentLocation=p,vehicleVerification='VERIFIED',
            availableFrom=(now()-timedelta(hours=1)).isoformat(),availableTo=(now()+timedelta(days=5)).isoformat(),
            licenceNumber='TEST123',licenceExpiry=(now()+timedelta(days=365)).isoformat(),documents=['a','b','c'])
        put(db,'trucks',truck,accounts['carrier']['id'])
        for index in range(2):
            value={**load,'id':f'LD-shared-{index}','reference':f'S{index}', 'status':'POSTED',
                'transportMode':'SHARED','sharingRestrictions':'','specialRequirements':'','trucksRequired':1,
                'weightKg':10000,'volumeM3':20,'origin':p,'destination':{**p,'lat':-25.8,'label':'Test delivery'},
                'pickupWindow':{'from':(now()+timedelta(hours=1)).isoformat(),'to':(now()+timedelta(hours=8)).isoformat()},
                'deliveryBy':(now()+timedelta(days=1)).isoformat()}
            put(db,'loads',value,accounts['owner']['id'])
    db_call(seed)

def test_shared_recommendations_are_scoped_and_readonly(client, accounts):
    seed_shared(accounts)
    assert client.get('/api/v1/shared-loads').status_code == 401
    login(client,'carrier')
    response=client.get('/api/v1/shared-loads')
    assert response.status_code == 200,response.text
    body=response.json()
    assert body['recommendationsOnly'] and len(body['items'])==1
    assert body['items'][0]['peakKg']==20000
    assert client.get('/api/v1/shared-loads?max_extra_km=-1').status_code==422
    assert client.get('/api/v1/shared-loads').json()['items']==body['items']
    login(client,'outsider')
    outsider_response = client.get('/api/v1/shared-loads')
    assert outsider_response.status_code == 200
    assert outsider_response.json()['items'] == []
    login(client,'other')
    assert client.get('/api/v1/shared-loads').status_code==403
