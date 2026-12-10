from copy import deepcopy
from datetime import datetime, timezone
import pytest
from app.services.shared_loads import plan_pair

@pytest.fixture(autouse=True)
def clean_database():
    """Pure planner checks do not need database reset."""
    yield

NOW = datetime(2027,1,1,7,tzinfo=timezone.utc)
def place(lat): return {'lat':lat,'lng':28.2,'label':str(lat),'province':'GP'}
def load(ident, origin, dest):
    return {'id':ident,'transportMode':'SHARED','cargoType':'GENERAL_PALLETISED','weightKg':8000,'volumeM3':10,'origin':place(origin),'destination':place(dest),'pickupWindow':{'from':'2027-01-01T07:00:00Z','to':'2027-01-01T12:00:00Z'},'deliveryBy':'2027-01-01T18:00:00Z'}
A, B = load('A',-25.7,-25.8), load('B',-25.71,-25.81)
TRUCK = {'allowLoadSharing':True,'status':'AVAILABLE','payloadCapacityKg':20000,'volumeCapacityM3':30,'currentLocation':place(-25.7),'availableFrom':'2027-01-01T06:00:00Z','availableTo':'2027-01-01T20:00:00Z'}

def test_plan_is_ordered_capacity_safe_and_readonly():
    before=deepcopy((A,B,TRUCK))
    plan=plan_pair(A,B,TRUCK,NOW)
    assert plan and len(plan['stops'])==4
    assert plan['peakKg']==16000 and plan['peakM3']==20
    assert plan['stops'][-1]['onboardKg']==0
    for ident in ('A','B'):
        assert [stop['kind'] for stop in plan['stops'] if stop['loadId']==ident]==['PICKUP','DELIVERY']
    assert (A,B,TRUCK)==before

@pytest.mark.parametrize('changes',[{'payloadCapacityKg':15000},{'volumeCapacityM3':19},{'allowLoadSharing':False},{'status':'RESERVED'},{'volumeCapacityM3':None}])
def test_reject_vehicle_or_combined_capacity(changes):
    assert plan_pair(A,B,{**TRUCK,**changes},NOW) is None

@pytest.mark.parametrize('changes',[{'transportMode':'DEDICATED'},{'cargoType':'HAZARDOUS'},{'sharingRestrictions':'No chemicals'},{'specialRequirements':'Food only'},{'volumeM3':0},{'trucksRequired':2},{'stops':[{}, {}, {}]},{'pickupWindow':{'from':'2027-01-01T06:00:00Z','to':'2027-01-01T06:30:00Z'}},{'deliveryBy':'2027-01-01T07:00:00Z'}])
def test_reject_shipments(changes):
    assert plan_pair(A,{**B,**changes},TRUCK,NOW) is None

def test_detour_limit_applies_to_each_customer():
    assert plan_pair(A,B,TRUCK,NOW,max_minutes=0) is None

def test_expired_availability_rejected():
    assert plan_pair(A,B,{**TRUCK,'availableTo':'2027-01-01T07:01:00Z'},NOW) is None


def test_exact_approved_order_is_revalidated_without_reordering():
    plan = plan_pair(A, B, TRUCK, NOW)
    assert plan_pair(A, B, TRUCK, NOW, stop_order=plan['stops'])
    invalid = [plan['stops'][2], *plan['stops'][:2], plan['stops'][3]]
    assert plan_pair(A, B, TRUCK, NOW, stop_order=invalid) is None
    # A fresh optimizer can choose A first; the approved B-first route misses A.
    a = {**A, 'pickupWindow': {**A['pickupWindow'], 'to': '2027-01-01T07:05:00Z'}}
    b_first = [
        {'loadId': 'B', 'kind': 'PICKUP'}, {'loadId': 'A', 'kind': 'PICKUP'},
        {'loadId': 'A', 'kind': 'DELIVERY'}, {'loadId': 'B', 'kind': 'DELIVERY'}]
    assert plan_pair(a, B, TRUCK, NOW)
    assert plan_pair(a, B, TRUCK, NOW, stop_order=b_first) is None


def test_pair_score_uses_combined_capacity_and_preserves_safeguards():
    from app.services.shared_loads import pair_eligible
    from app.services.matching import score, DEFAULT_MATCHING_CONFIG
    config = {**DEFAULT_MATCHING_CONFIG, 'minimumScore': 70,
        'requireValidLicence': False, 'requireDocuments': False,
        'weights': {'capacity': 100, 'proximity': 0, 'timing': 0, 'lane': 0, 'rating': 0}}
    truck = {**TRUCK, 'bodyType': 'FLATBED'}
    a, b = {**A, 'ownerId': 'one'}, {**B, 'ownerId': 'two'}
    parties = {'one': {'verification': 'VERIFIED'}, 'two': {'verification': 'VERIFIED'}}
    operator = {'verification': 'VERIFIED'}
    assert score(a, truck, operator, parties['one'], config)['score'] < 70
    assert pair_eligible(a, b, truck, operator, parties, config)
    assert not pair_eligible(a, b, truck, operator,
        {**parties, 'two': {'verification': 'VERIFIED', 'suspended': True}}, config)
