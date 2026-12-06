import pytest
from pydantic import ValidationError
from app.schemas.domain import LoadInput, Truck

@pytest.fixture(autouse=True)
def clean_database():
    """Schema-only checks do not access or reset database records."""
    yield

BASE = dict(ownerId='test-owner', cargoType='GENERAL_PALLETISED', weightKg=8000,
    origin=dict(label='Test origin', lat=-25.7, lng=28.2, province='GP'),
    destination=dict(label='Test destination', lat=-26.1, lng=28.1, province='GP'),
    distanceKm=50, pickupWindow={'from':'2027-01-02T08:00:00+02:00','to':'2027-01-02T10:00:00+02:00'},
    deliveryBy='2027-01-02T17:00:00+02:00')

def test_legacy_load_is_dedicated():
    assert LoadInput.model_validate(BASE).transportMode == 'DEDICATED'

def test_shared_consent_roundtrip():
    load = LoadInput.model_validate({**BASE, 'transportMode':'SHARED', 'volumeM3':20, 'sharingRestrictions':'Keep dry'})
    assert LoadInput.model_validate(load.model_dump(by_alias=True)).sharingRestrictions == 'Keep dry'

@pytest.mark.parametrize('changes', [{'volumeM3':None}, {'volumeM3':0}, {'trucksRequired':2}, {'cargoType':'HAZARDOUS'}, {'cargoType':'LIVESTOCK'}, {'cargoType':'REFRIGERATED'}, {'sharingRestrictions':'x'*2001}])
def test_reject_unsupported_sharing(changes):
    with pytest.raises(ValidationError):
        LoadInput.model_validate({**BASE, 'transportMode':'SHARED', 'volumeM3':20, **changes})

def test_truck_sharing_defaults_off():
    assert Truck.model_fields['allowLoadSharing'].default is False
