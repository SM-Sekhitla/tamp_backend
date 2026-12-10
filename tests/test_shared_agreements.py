from datetime import timedelta
import pytest
from .conftest import db_call, login
from .test_shared_load_endpoint import seed_shared
from app.services.records import needed, put
from app.services.rbac import primary_organisation_id
from app.db.models import Party, SharedLoadAgreement
from app.core.security import now


def setup(client,accounts):
    seed_shared(accounts)
    def other_owner(db):
        row=needed(db,'loads','LD-shared-1')
        row.data={**row.data,'ownerId':accounts['other']['id']}
        row.owner_id=accounts['other']['id']
        row.organisation_id=primary_organisation_id(db,db.get(Party,accounts['other']['id']))
    db_call(other_owner)
    login(client,'carrier')
    item=client.get('/api/v1/shared-loads').json()['items'][0]
    from .test_shared_road_review import proofs
    review=client.post('/api/v1/shared-loads/validate',json={
        'recommendationId':item['id'],'reviewHash':item['reviewHash'],**proofs(item)})
    assert review.status_code==200,review.text
    payload={'validationToken':review.json()['validationToken'],'recommendationId':item['id'],'reviewHash':item['reviewHash'],'rates':{'LD-shared-0':1200,'LD-shared-1':900},'agreed':True}
    response=client.post('/api/v1/shared-loads/agreements',json=payload)
    assert response.status_code==200,response.text
    return response.json(),payload


def respond(client,record,**kwargs):
    return client.post('/api/v1/shared-loads/agreements/'+record['id']+'/respond',json={'action':'approve','termsHash':record['termsHash'],'agreed':True,**kwargs})


def test_two_customers_atomic_hold_privacy_retry_cancel(client,accounts):
    record,payload=setup(client,accounts)
    assert record['status']=='PENDING'
    assert client.post('/api/v1/shared-loads/agreements',json=payload).json()['id']==record['id']
    assert respond(client,record).status_code==403
    login(client,'outsider')
    assert client.get('/api/v1/shared-loads/agreements').json()==[]
    assert respond(client,record).status_code==404
    login(client,'owner')
    view=client.get('/api/v1/shared-loads/agreements').json()[0]
    assert len(view['shipments'])==1 and view['shipments'][0]['rate']['amount']==1200
    assert len([s for s in view['stops'] if s.get('sharedStop')])==2
    assert all('place' not in s for s in view['stops'] if s.get('sharedStop'))
    assert respond(client,record,agreed=False).status_code==422
    result=respond(client,record)
    assert result.status_code==200,result.text
    assert result.json()['status']=='PENDING'
    assert respond(client,record).json()['approvedCount']==1
    def state(db): return needed(db,'trucks','TR-test').data['status']
    assert db_call(state)=='AVAILABLE'
    login(client,'other')
    result=respond(client,record)
    assert result.status_code==200,result.text
    assert result.json()['status']=='AGREED'
    assert db_call(state)=='RESERVED'
    assert respond(client,record).json()['status']=='AGREED'
    assert respond(client,record,action='cancel',reason='').status_code==422
    cancelled=respond(client,record,action='cancel',reason='Customer schedule changed')
    assert cancelled.status_code==200,cancelled.text
    assert db_call(state)=='AVAILABLE'
    def released(db): return [needed(db,'loads',ident).data['status'] for ident in ('LD-shared-0','LD-shared-1')]
    assert db_call(released)==['POSTED','POSTED']
    assert respond(client,record).status_code==409

@pytest.mark.parametrize('change',['terms','expired','committed'])
def test_changed_expired_or_committed_proposal_cannot_hold(client,accounts,change):
    record,_=setup(client,accounts)
    def mutate(db):
        if change=='expired':
            row=db.get(SharedLoadAgreement,record['id'])
            row.data={**row.data,'expiresAt':(now()-timedelta(minutes=1)).isoformat()}
        else:
            load=needed(db,'loads','LD-shared-1')
            load.data={**load.data,**({'weightKg':12000} if change=='terms' else {'status':'MATCHED'})}
    db_call(mutate)
    login(client,'owner')
    assert respond(client,record).status_code==409
    assert client.get('/api/v1/shared-loads/agreements').json()[0]['approvedCount']==0
