"""One driver journey; per-shipment proofs and close-out, never legacy synthetic loads."""
from datetime import timedelta
from sqlalchemy import select
from app.core.errors import require
from app.core.security import now, iso, new_id
from app.db.models import SharedJourney, SharedLoadAgreement, OrganisationMembership, Party, MODELS
from app.services.domain import lock_domain, audit
from app.services.records import needed, put
from app.services.matching import distance, dt, score, matching_config
from app.services.shared_loads import fingerprint
from app.services.maps import verify_route_token
from app.services.notifications import notify_user

ACTIVE={'NEEDS_DRIVER','OFFERED','READY','IN_PROGRESS','DECLINED'}


def render(db,party,row):
    agreement=db.get(SharedLoadAgreement,row.agreement_id)
    org=db.info.get('active_organisation_id')
    from app.api.deps import is_admin
    admin=is_admin(party)
    driver=party.id==row.driver_id and party.data.get('role')=='DRIVER'
    carrier=org==row.supplier_id and party.data.get('role')!='DRIVER'
    require(admin or carrier or driver or (party.data.get('role')!='DRIVER' and org in (agreement.first_owner_id,agreement.second_owner_id)),'Journey not found',404)
    owned={s['id'] for s in agreement.data['shipments'] if admin or carrier or driver or s['organisationId']==org}
    value=dict(row.data)
    value['stops']=[stop if stop['loadId'] in owned else {'kind':stop['kind'],'status':stop['status'],'arrivalAt':stop['arrivalAt'],'sharedStop':True} for stop in value['stops']]
    value['allocations']=[{**item,**({'rate':next(s['rate'] for s in agreement.data['shipments'] if s['id']==item['loadId'])} if not driver else {})} for item in value['allocations'] if item['loadId'] in owned]
    value.pop('routes',None)
    value.pop('commands',None)
    value.pop('delayAlerts',None)
    from app.services.shared_operations import tracking
    value['tracking']=tracking(row, owned)
    if row.status not in ('IN_PROGRESS','EXCEPTION'):
        value.pop('livePosition',None)
    for allocation in value['allocations']:
        feedback=allocation.get('rating')
        if feedback:
            allocation['rating']={key:feedback[key] for key in ('companyStars','driverStars','comment','at')}
        allocation['canRate']=party.data.get('role')=='FREIGHT_OWNER' and party.data.get('verification')=='VERIFIED' and not party.data.get('suspended') and not admin and not carrier and allocation['status']=='DELIVERED' and not feedback
    value['exceptions']=[{**item,'loadIds':[ident for ident in item['loadIds'] if ident in owned]} for item in value.get('exceptions',[]) if any(ident in owned for ident in item['loadIds'])]
    value['canCancel']=not driver and row.status in ('NEEDS_DRIVER','OFFERED','READY','DECLINED') and not any(item.get('pickupProof') for item in row.data['allocations'])
    value['isAdmin']=admin
    if driver:
        value['allocations']=[{key:val for key,val in item.items() if key!='invoiceId'} for item in value['allocations']]
    if not carrier and not driver and all(item['status'] in ('DELIVERED','CANCELLED') for item in value['allocations']):
        value.pop('livePosition',None)
    return {**value,'id':row.id,'status':row.status,'isDriver':driver,'isTransporter':carrier,'driverId':row.driver_id,'agreementId':row.agreement_id}


def listing(db,party):
    org=db.info.get('active_organisation_id')
    statement=select(SharedJourney)
    if party.data['role']=='DRIVER': statement=statement.where(SharedJourney.driver_id==party.id,SharedJourney.supplier_id==org)
    elif party.data['role'] not in ('ADMIN','system_super_user'):
        ids=select(SharedLoadAgreement.id).where((SharedLoadAgreement.supplier_id==org)|(SharedLoadAgreement.first_owner_id==org)|(SharedLoadAgreement.second_owner_id==org))
        statement=statement.where(SharedJourney.agreement_id.in_(ids))
    return [render(db,party,row) for row in db.scalars(statement.order_by(SharedJourney.id.desc()).limit(100))]


def activate(db,party,ident,payload):
    lock_domain(db)
    agreement=db.get(SharedLoadAgreement,ident)
    org=db.info.get('active_organisation_id')
    require(agreement and agreement.supplier_id==org and party.data['role']=='TRANSPORTER','Agreement not found',404)
    existing=db.scalar(select(SharedJourney).where(SharedJourney.agreement_id==ident))
    if existing: return render(db,party,existing)
    require(agreement.status=='AGREED','All customer approvals are required',409)
    require(payload.termsHash==agreement.data['termsHash'],'Agreement changed; review it again',409)
    truck=needed(db,'trucks',agreement.truck_id)
    loads=[needed(db,'loads',ident) for ident in (agreement.first_load_id,agreement.second_load_id)]
    require(truck.data['status']=='RESERVED' and all(load.data['status']=='MATCHED' for load in loads),'Reserved capacity changed',409)
    # Status changes from the final hold are expected; every other agreed field stays exact.
    comparable_truck={**truck.data,'status':'AVAILABLE'}
    comparable_loads=[{**load.data,'status':'POSTED'} for load in loads]
    require(fingerprint(comparable_truck,comparable_loads,agreement.data['maxExtraKm'],agreement.data['maxExtraMinutes'])==agreement.data['fingerprint'],'Details changed after approval; cancel and request fresh terms',409)
    config=matching_config(db)
    operator=db.get(Party,truck.data['transporterId'])
    for load in loads:
        owner=db.get(Party,load.data['ownerId'])
        result=score({**load.data,'status':'POSTED'},comparable_truck,operator.data if operator else {},owner.data if owner else {},config)
        require(result['passed'] and result['score']>=config['minimumScore'],'Compliance or eligibility changed',409)
    planned=agreement.data['plan']['stops']
    require(len(payload.routeTokens)==len(planned),'Validate every route leg',422)
    place=truck.data['currentLocation']; clock=max(now(),dt(truck.data['availableFrom'])); routes=[]; stops=[]
    by_id={load.id:load.data for load in loads}
    for index,stop in enumerate(planned):
        token=verify_route_token(payload.routeTokens[index])
        near=lambda a,b: abs(a['lat']-b['lat'])<0.000001 and abs(a['lng']-b['lng'])<0.000001
        require(near(token['origin'],place) and near(token['destination'],stop['place']) and not token.get('waypoints'),'Road route does not match the agreed stop order',409)
        route=token['route']
        require((route.get('provider') in ('valhalla','tomtom') or (near(place,stop['place']) and route.get('distanceKm')==0)) and route.get('durationMin',-1)>=0 and route.get('distanceKm',-1)>=0,'A verified road route is required; estimated routes cannot activate shared work',409)
        clock+=timedelta(minutes=route['durationMin'])
        load=by_id[stop['loadId']]
        if stop['kind']=='PICKUP': clock=max(clock,dt(load['pickupWindow']['from']))
        deadline=dt(load['pickupWindow']['to'] if stop['kind']=='PICKUP' else load['deliveryBy'])
        require(clock<=deadline and clock<=dt(stop['arrivalAt'])+timedelta(minutes=1),'The road route changes the agreed timing; request fresh terms',409)
        stops.append({**stop,'arrivalAt':clock.isoformat(),'status':'PENDING'})
        routes.append(route);clock+=timedelta(minutes=15);place=stop['place']
    require(truck.data.get('alwaysAvailable') or clock<=dt(truck.data['availableTo']),'Road route exceeds vehicle availability',409)
    # Do not silently extend the customer's approved detour beyond the planning cap.
    require(sum(route['distanceKm'] for route in routes)<=agreement.data['plan']['distanceKm']+1,'Road distance exceeds the reviewed plan; request fresh terms',409)
    value={'truck':agreement.data['plan']['truck'],'stops':stops,'routes':routes,'revision':0,'nextStop':0,'driverName':None,
        'allocations':[{'loadId':load.id,'status':'SCHEDULED','progressPct':0,'pickupProof':None,'deliveryProof':None,'waybillNumber':new_id('SW')} for load in loads],
        'events':[{'event':'CREATED','at':iso()}],'createdAt':iso(),'progressPct':0,'reason':None}
    row=SharedJourney(id=new_id('SJ'),agreement_id=ident,supplier_id=org,driver_id=None,status='NEEDS_DRIVER',data=value)
    db.add(row);agreement.status='ACTIVE'
    for load in loads: put(db,'loads',{**load.data,'status':'CONFIRMED'})
    db.flush();audit(db,party,'SHARED_JOURNEY_CREATED','SHARED_LOAD',agreement.id,'Road-validated shared journey created')
    return render(db,party,row)


def assign(db,party,ident,payload):
    lock_domain(db);row=db.get(SharedJourney,ident)
    require(row and row.supplier_id==db.info['active_organisation_id'],'Journey not found',404)
    require(not row.data.get('routeNeedsReview'),'Validate the remaining road route before assigning a driver',409)
    require(row.status in ('NEEDS_DRIVER','OFFERED','READY','DECLINED'),'Assignment cannot change after departure',409)
    driver=db.get(Party,payload.driverId)
    member=db.scalar(select(OrganisationMembership).where(OrganisationMembership.organisation_id==row.supplier_id,OrganisationMembership.user_id==payload.driverId,OrganisationMembership.status=='ACTIVE'))
    require(driver and driver.data['role']=='DRIVER' and driver.data.get('verification')=='VERIFIED' and not driver.data.get('suspended') and member,'Select a verified organisation driver',409)
    if row.driver_id==driver.id and row.status in ('OFFERED','READY'): return render(db,party,row)
    from app.services.driver_compliance import require_dispatch_compliance
    require_dispatch_compliance(db,driver,row.supplier_id)
    # Conservative conflict policy until a shared scheduling calendar is available.
    for assignment in db.scalars(select(MODELS['dispatches']).where(MODELS['dispatches'].data['driverId'].as_string()==driver.id)):
        if assignment.data['status'] in ('OFFERED','ACCEPTED'):
            trip=needed(db,'trips',assignment.data['tripId'])
            require(trip.data['status'] in ('COMPLETED','CANCELLED'),'Driver has another active freight assignment',409)
    # Passenger availability is checked by the common booking helper below.
    require(not passenger_busy(db,driver.id),'Driver has an active passenger assignment',409)
    previous=row.driver_id
    row.driver_id=driver.id;row.status='OFFERED';row.data={**row.data,'driverName':driver.data.get('contactName','Driver'),'reason':None,'events':[*row.data['events'],{'event':'DRIVER_OFFERED','at':iso()}]}
    notify_user(db,driver.id,title='Shared journey assigned',detail='Two shipments and four ordered stops. Review in My Jobs → Shared jobs.',subject_type='SHARED_JOURNEY',subject_id=row.id,organisation_id=row.supplier_id)
    if previous: notify_user(db,previous,title='Shared assignment changed',detail='Your previous shared journey was reassigned.',subject_type='SHARED_JOURNEY',subject_id=row.id,organisation_id=row.supplier_id)
    db.flush();return render(db,party,row)


def passenger_busy(db,driver_id):
    for row in db.scalars(select(MODELS['charterBookings'])):
        if row.data.get('completedAt') or row.data.get('status') not in ('CONFIRMED','IN_PROGRESS'): continue
        for job in row.data.get('driverJobs',{}).values():
            if job.get('driverId')==driver_id and job.get('status') not in ('DECLINED','CANCELLED'):
                return True
    return False


def act(db,party,ident,payload):
    lock_domain(db);row=db.get(SharedJourney,ident)
    require(row and row.driver_id==party.id and row.supplier_id==db.info['active_organisation_id'],'Assignment not found',404)
    require(party.data.get('verification')=='VERIFIED' and not party.data.get('suspended'),'Driver account must be verified and active',403)
    member=db.scalar(select(OrganisationMembership).where(OrganisationMembership.organisation_id==row.supplier_id,OrganisationMembership.user_id==party.id,OrganisationMembership.status=='ACTIVE'))
    require(member,'Active driver membership is required',403)
    data=dict(row.data)
    if payload.action=='POSITION':
        require(row.status in ('IN_PROGRESS','EXCEPTION') and payload.lat is not None and payload.lng is not None and payload.accuracyM is not None,'Active journey and GPS position required',409)
        from app.services.shared_operations import delay_alerts
        row.data=delay_alerts(db,row,{**data,'livePosition':{'lat':payload.lat,'lng':payload.lng,'accuracyM':payload.accuracyM,'at':iso()}})
        db.flush();return render(db,party,row)
    if payload.revision==data['revision']-1 and data.get('lastAction')==payload.action: return render(db,party,row)
    require(payload.revision==data['revision'],'Journey changed. Refresh before continuing.',409)
    if payload.action in ('ACCEPT','DECLINE'):
        require(row.status=='OFFERED','This offer is no longer awaiting response',409)
        require(payload.action!='DECLINE' or payload.reason and payload.reason.strip(),'Give a reason for declining',422)
        row.status='READY' if payload.action=='ACCEPT' else 'DECLINED'
        data['reason']=payload.reason
    elif payload.action=='START':
        require(not data.get('routeNeedsReview'),'The remaining route must be validated before departure',409)
        require(row.status=='READY','Accept the assignment before departure',409)
        from app.services.driver_compliance import require_dispatch_compliance
        require_dispatch_compliance(db,party,row.supplier_id,exclude_shared_journey_id=row.id)
        row.status='IN_PROGRESS'
        from app.services.shared_operations import milestone
        milestone(db,row,{a['loadId'] for a in data['allocations'] if a['status']!='CANCELLED'},'Shared journey started','The driver has departed. Follow your own shipment in the shared-load workspace.')
        agreement=db.get(SharedLoadAgreement,row.agreement_id);truck=needed(db,'trucks',agreement.truck_id)
        put(db,'trucks',{**truck.data,'status':'ON_TRIP'})
    else:
        require(payload.action=='COMPLETE_STOP' and row.status=='IN_PROGRESS','Start the journey and follow the stop order',409)
        require(payload.recipientName and payload.recipientName.strip(),'Enter the handover contact name',422)
        require(payload.lat is not None and payload.lng is not None and payload.accuracyM is not None and payload.accuracyM<=100,'A recent accurate GPS fix is required',422)
        stop=dict(data['stops'][data['nextStop']])
        # distance uses the existing 1.25 road factor; radius is intentionally conservative.
        require(distance({'lat':payload.lat,'lng':payload.lng},stop['place'])<=0.25,'You must be at the current stop to record the handover',409)
        proof={'id':new_id('SP'),'recipientName':payload.recipientName.strip(),'at':iso(),'byUserId':party.id,'lat':payload.lat,'lng':payload.lng,'accuracyM':payload.accuracyM,'kind':stop['kind'],'loadId':stop['loadId']}
        stop.update(status='COMPLETED',proof=proof)
        data['stops']=[stop if i==data['nextStop'] else item for i,item in enumerate(data['stops'])]
        allocations=[]
        for item in data['allocations']:
            if item['loadId']==stop['loadId']:
                delivered=stop['kind']=='DELIVERY'
                item={**item,'status':'DELIVERED' if delivered else 'COLLECTED','progressPct':100 if delivered else 50, 'deliveryProof' if delivered else 'pickupProof':proof}
                if delivered:
                    load=needed(db,'loads',item['loadId']);put(db,'loads',{**load.data,'status':'COMPLETED'})
            allocations.append(item)
        data['allocations']=allocations
        from app.services.shared_operations import milestone
        waybill=next(a['waybillNumber'] for a in allocations if a['loadId']==stop['loadId'])
        milestone(db,row,{stop['loadId']},'Shared shipment delivered' if stop['kind']=='DELIVERY' else 'Shared shipment collected',f'Waybill {waybill}: handover recorded. Review the proof and shipment status.')
        from app.services.shared_exceptions import recalculate
        recalculate(data)
        if stop['kind']=='DELIVERY':
            from app.services.shared_finance import issue
            invoice=issue(db,row,stop['loadId'],allocations=data['allocations'])
            data['allocations']=[{**item,'invoiceId':invoice.id} if item['loadId']==stop['loadId'] else item for item in data['allocations']]
        if data['nextStop']==len(data['stops']):
            row.status='COMPLETED';data['completedAt']=iso()
            agreement=db.get(SharedLoadAgreement,row.agreement_id);agreement.status='COMPLETED'
            truck=needed(db,'trucks',agreement.truck_id)
            put(db,'trucks',{**truck.data,'status':'AVAILABLE' if truck.data.get('alwaysAvailable') else 'OFFLINE'})
    data.update(revision=data['revision']+1,lastAction=payload.action,events=[*data['events'],{'event':payload.action,'at':iso()}])
    row.data=data;db.flush();audit(db,party,'SHARED_'+payload.action,'SHARED_LOAD',row.agreement_id,'Shared journey updated')
    return render(db,party,row)
