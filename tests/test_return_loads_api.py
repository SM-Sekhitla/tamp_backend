"""Run only with TEST_DATABASE_URL pointing at a dedicated test database."""
from .conftest import login, result
from .test_workflow import fixtures, sync


def test_return_loads_requires_login(client):
    assert client.get('/api/v1/return-loads').status_code == 401


def test_preferences_and_empty_recommendations(client, accounts):
    _, truck, _ = fixtures(accounts)
    login(client, 'carrier')
    result(sync(client, trucks=[truck]))
    url = f"/api/v1/return-loads/{truck['id']}/preferences"
    payload = {"enabled": True, "radiusKm": 80, "turnaroundMinutes": 90, "preferredDestination": None}
    assert client.put(url, json=payload).status_code == 200
    response = client.get('/api/v1/return-loads')
    assert response.status_code == 200
    body = response.json()
    assert body['items'] == []  # An idle truck is handled by normal matching.
    assert body['trucks'][0]['preferences'] == payload
    assert client.put(url, json={**payload, 'radiusKm': 0}).status_code == 422
    login(client, 'owner')
    assert client.put(url, json=payload).status_code == 403
