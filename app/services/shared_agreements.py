"""Shared planning agreements. Road-reviewed terms and atomic final capacity holds."""
from datetime import timedelta
from sqlalchemy import select, or_
from app.core.errors import require
from app.core.security import iso, new_id, now
from app.db.models import SharedLoadAgreement, ReturnLoadReservation
from app.services.domain import lock_domain, audit
from app.services.records import needed, put
from app.services.shared_loads import list_recommendations, fingerprint
from app.services.notifications import notify_organisation


def visible(db, row):
    org = db.info.get('active_organisation_id')
    return org in [row.supplier_id, row.first_owner_id, row.second_owner_id]


def render(db, row):
    data, org = row.data, db.info['active_organisation_id']
    carrier = org == row.supplier_id
    shipments = [load for load in data['shipments'] if carrier or load['organisationId'] == org]
    ids = {load['id'] for load in shipments}
    stops = [stop if stop['loadId'] in ids else {'kind':stop['kind'], 'arrivalAt':stop['arrivalAt'], 'sharedStop':True} for stop in data['plan']['stops']]
    return {'id':row.id,'status':row.status, 'termsHash':data['termsHash'], 'createdAt':data['createdAt'],
        'expiresAt':data['expiresAt'], 'isTransporter':carrier, 'shipments':shipments,
        'truck':data['plan']['truck'], 'stops':stops, 'distanceKm':data['plan']['distanceKm'],
        'extraKm':data['plan']['extraKm'],'extraMinutes':data['plan']['extraMinutes'],
        'roadValidated':data['plan'].get('roadValidated',False),
        'validatedAt':data['plan'].get('validatedAt'),
        'durationMinutes':data['plan'].get('durationMinutes'),
        'completionAt':data['plan'].get('completionAt'),
        **({'routes':data['plan'].get('routes',[])} if carrier else {}),
        'approvedCount':len(data['approvals']), 'requiredApprovals':len(set([row.first_owner_id,row.second_owner_id])),
        'approvedByMyCompany':org in data['approvals'], 'history':data['history']}


def listing(db, party):
    org = db.info['active_organisation_id']
    rows = db.scalars(select(SharedLoadAgreement).where(or_(SharedLoadAgreement.supplier_id==org,
        SharedLoadAgreement.first_owner_id==org,SharedLoadAgreement.second_owner_id==org)).order_by(SharedLoadAgreement.created_at.desc()).limit(100))
    return [render(db,row) for row in rows]


def notify(db,row,title):
    for org in set([row.supplier_id,row.first_owner_id,row.second_owner_id]):
        notify_organisation(db,org,title=title,detail='Review your shared-load agreement in Matches & Offers or Engagements.',subject_type='SHARED_LOAD',subject_id=row.id,role_ids={'ROLE-TRANSPORTER','ROLE-DISPATCHER','ROLE-FREIGHT-OWNER','ROLE-CARGO-OPERATOR'})


def propose(db,party,payload):
    lock_domain(db)
    org = db.info['active_organisation_id']
    require(party.data['role']=='TRANSPORTER','Only the transporter can propose this plan',403)
    from app.services.shared_road_plan import read_review, schedule, unchanged
    reviewed = read_review(payload.validationToken,org,payload.reviewHash,payload.recommendationId,
                           payload.maxExtraKm,payload.maxExtraMinutes)
    # Idempotent retry of the exact same reviewed proposal, including prices.
    for row in db.scalars(select(SharedLoadAgreement).where(SharedLoadAgreement.supplier_id==org,SharedLoadAgreement.status.in_(['PENDING','AGREED']))):
        if row.data['reviewHash']==payload.reviewHash and row.data['rates']==payload.rates and row.data['plan']==reviewed:
            return render(db,row)
    candidates = list_recommendations(db,party,payload.maxExtraKm,payload.maxExtraMinutes)['items']
    plan = next((item for item in candidates if item['id']==payload.recommendationId and item['reviewHash']==payload.reviewHash),None)
    require(plan is not None,'This shared plan changed or is no longer eligible. Refresh suggestions.',409)
    loads = [needed(db,'loads',item['id']) for item in plan['shipments']]
    require(set(payload.rates)=={load.id for load in loads},'Provide a separate price for each shipment',422)
    require(all(load.organisation_id and load.organisation_id!=org for load in loads),'Shipments must belong to customer organisations',409)
    truck = needed(db,'trucks',plan['truck']['id'])
    fresh=schedule(reviewed,truck.data,[load.data for load in loads],reviewed['routes'],
                   reviewed['directRoutes'],now(),payload.maxExtraKm,payload.maxExtraMinutes)
    unchanged(reviewed,fresh)
    plan=reviewed
    # One active proposal per truck prevents multiple confusing customer requests.
    require(not db.scalar(select(SharedLoadAgreement.id).where(SharedLoadAgreement.truck_id==truck.id,SharedLoadAgreement.status.in_(['PENDING','AGREED']))),'This truck already has a shared agreement. Cancel it before proposing another.',409)
    ident=new_id('SA'); created=iso()
    shipments=[{'id':load.id,'organisationId':load.organisation_id,'weightKg':load.data['weightKg'],
        'volumeM3':load.data['volumeM3'],'origin':load.data['origin'],'destination':load.data['destination'],
        'rate':{'amount':payload.rates[load.id],'currency':'ZAR','vat':'incl'}} for load in loads]
    value={'plan':plan,'shipments':shipments,'rates':payload.rates,'reviewHash':payload.reviewHash,
        'fingerprint':fingerprint(truck.data,[load.data for load in loads],payload.maxExtraKm,payload.maxExtraMinutes),
        'maxExtraKm':payload.maxExtraKm,'maxExtraMinutes':payload.maxExtraMinutes,
        'createdAt':created,'expiresAt':(now()+timedelta(hours=24)).isoformat(),'approvals':{},
        'history':[{'event':'PROPOSED','at':created}], 'termsHash':fingerprint(plan,shipments,payload.maxExtraKm,payload.maxExtraMinutes)}
    row=SharedLoadAgreement(id=ident,truck_id=truck.id,first_load_id=loads[0].id,second_load_id=loads[1].id,
        supplier_id=org,first_owner_id=loads[0].organisation_id,second_owner_id=loads[1].organisation_id,
        status='PENDING',created_at=now(),data=value)
    db.add(row); db.flush()
    audit(db,party,'SHARED_LOAD_PROPOSED','SHARED_LOAD',ident,'Shared plan proposed; no capacity held')
    notify(db,row,'Shared-load agreement ready for review')
    return render(db,row)


def respond(db,party,ident,payload):
    lock_domain(db)
    row=db.get(SharedLoadAgreement,ident)
    require(row is not None and visible(db,row),'Agreement not found',404)
    data,org=dict(row.data),db.info['active_organisation_id']
    require(payload.termsHash==data['termsHash'],'Agreement terms changed. Review them again.',409)
    if payload.action in ('cancel','reject'):
        require(payload.reason and payload.reason.strip(),'Please give a reason',422)
        if row.status in ('CANCELLED','REJECTED'): return render(db,row)
        require(row.status in ('PENDING','AGREED'),'Agreement cannot be changed',409)
        if row.status=='AGREED':
            truck=needed(db,'trucks',row.truck_id)
            require(truck.data['status']=='RESERVED','This vehicle has entered operations; use operational cancellation.',409)
            put(db,'trucks',{**truck.data,'status':'AVAILABLE'})
            for ident in (row.first_load_id,row.second_load_id):
                load=needed(db,'loads',ident)
                require(load.data['status']=='MATCHED','Shipment state changed; contact support.',409)
                put(db,'loads',{**load.data,'status':'POSTED'})
        row.status='REJECTED' if payload.action=='reject' else 'CANCELLED'
        data['history']=[*data['history'],{'event':row.status,'at':iso(),'reason':payload.reason.strip()}]
        row.data=data; db.flush()
        audit(db,party,'SHARED_LOAD_'+row.status,'SHARED_LOAD',row.id,payload.reason.strip())
        notify(db,row,'Shared-load agreement '+row.status.lower())
        return render(db,row)
    require(org in [row.first_owner_id,row.second_owner_id],'Only a participating Freight Owner may approve',403)
    require(payload.agreed,'Confirm the displayed plan and your price',422)
    require(row.status in ('PENDING','AGREED'),'Agreement is no longer open',409)
    if row.status=='AGREED' or org in data['approvals']: return render(db,row)
    require(row.status=='PENDING','Agreement is no longer open',409)
    from app.services.matching import dt
    require(dt(data['expiresAt'])>now(),'This proposal expired. Ask for a fresh proposal.',409)
    truck=needed(db,'trucks',row.truck_id)
    loads=[needed(db,'loads',ident) for ident in (row.first_load_id,row.second_load_id)]
    require(fingerprint(truck.data,[load.data for load in loads],data['maxExtraKm'],data['maxExtraMinutes'])==data['fingerprint'],
        'Vehicle or shipment details changed. Cancel this proposal and request fresh terms.',409)
    # Revalidate live safeguards/availability under the shared commercial lock.
    from app.services.shared_loads import pair_eligible
    from app.services.matching import matching_config
    config=matching_config(db)
    owners={load.data['ownerId']: needed_party(db,load.data['ownerId']) for load in loads}
    require(pair_eligible(loads[0].data,loads[1].data,truck.data,
        needed_party(db,truck.data['transporterId']),owners,config),
        'Vehicle or shipment eligibility changed',409)
    if data['plan'].get('roadValidated'):
        from app.services.shared_road_plan import schedule, unchanged
        fresh=schedule(data['plan'],truck.data,[load.data for load in loads],data['plan']['routes'],
                       data['plan']['directRoutes'],now(),data['maxExtraKm'],data['maxExtraMinutes'])
        unchanged(data['plan'],fresh)
    else:
        require(False,'This older proposal needs road validation. Cancel it and request fresh customer approvals.',409)
    approvals={**data['approvals'],org:{'at':iso(),'userId':party.id}}
    data['approvals']=approvals
    data['history']=[*data['history'],{'event':'CUSTOMER_APPROVED','at':iso()}]
    if all(owner in approvals for owner in set([row.first_owner_id,row.second_owner_id])):
        require(truck.data['status']=='AVAILABLE' and all(load.data['status']=='POSTED' for load in loads),'A shipment or vehicle was committed elsewhere',409)
        require(not db.scalar(select(ReturnLoadReservation.id).where(ReturnLoadReservation.status.in_(['REQUESTED','RESERVED']),or_(ReturnLoadReservation.truck_id==truck.id,ReturnLoadReservation.load_id.in_([load.id for load in loads])))),'A return-load reservation conflicts with this plan',409)
        put(db,'trucks',{**truck.data,'status':'RESERVED'})
        for load in loads: put(db,'loads',{**load.data,'status':'MATCHED'})
        row.status='AGREED'
        data['history']=[*data['history'],{'event':'CAPACITY_HELD','at':iso()}]
    row.data=data;db.flush()
    audit(db,party,'SHARED_LOAD_APPROVED','SHARED_LOAD',row.id,'Customer approved shared terms')
    notify(db,row,'Shared-load capacity held' if row.status=='AGREED' else 'Shared-load approval received')
    return render(db,row)


def needed_party(db,ident):
    from app.db.models import Party
    party=db.get(Party,ident)
    require(party is not None,'Participant unavailable',409)
    return party.data
