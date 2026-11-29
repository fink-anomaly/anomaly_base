from hashlib import sha256

import pytest


SETTINGS = '/user/notification-settings'
DEFAULTS = {'notification_count': None, 'filter': None}


def test_account_can_save_and_restore_notification_settings(client, headers):
    assert client.get(SETTINGS, headers=headers).json() == DEFAULTS
    configured = {'notification_count': 0, 'filter': {
        'ztf_years': [2026, 2027], 'min_abs_galactic_latitude': 30.5,
    }}
    assert client.put(SETTINGS, headers=headers, json=configured).json() == configured
    assert client.get(SETTINGS, headers=headers).json() == configured

    assert client.post('/user/signup', json={'name': 'another', 'password': 'example'}).status_code == 200
    signin = client.post('/user/signin', data={'username': 'another', 'password': 'example'}).json()
    another = {'Authorization': 'Bearer ' + signin['access_token']}
    assert client.get(SETTINGS, headers=another).json() == DEFAULTS
    assert client.put(SETTINGS, headers=another, json={'notification_count': 25, 'filter': {}}).status_code == 200
    assert client.get(SETTINGS, headers=headers).json() == configured

    assert client.put(SETTINGS, headers=headers, json=DEFAULTS).status_code == 200
    assert client.get(SETTINGS, headers=headers).json() == DEFAULTS


@pytest.mark.parametrize('preferences', [
    {'notification_count': -1},
    {'notification_count': 501},
    {'notification_count': '12'},
    {'filter': {'ztf_years': [26]}},
    {'filter': {'min_abs_galactic_latitude': 91}},
    {'filter': {'expression': '   '}},
    {'filter': {'expression': 'objectId IS NOT NULL', 'ztf_years': [2026]}},
    {'username': 'another'},
])
def test_notification_settings_reject_invalid_values(client, headers, preferences):
    assert client.put(SETTINGS, headers=headers, json=preferences).status_code == 422
    assert client.get(SETTINGS, headers=headers).json() == DEFAULTS


def test_notification_settings_require_authentication(client):
    assert client.get(SETTINGS).status_code == 401
    assert client.put(SETTINGS, json=DEFAULTS).status_code == 401


def test_spark_validation_applies_only_to_the_saved_expression(client, headers, app_module):
    url = SETTINGS + '/validation'
    expression = "objectId LIKE 'ZTF26%' AND rb >= 0.9"
    preferences = {'notification_count': 15, 'filter': {'expression': expression}}
    assert client.put(SETTINGS, headers=headers, json=preferences).json() == preferences
    assert client.get(url, headers=headers).json() == {'result': 'pending'}
    outcome = {'expression_hash': sha256(expression.encode()).hexdigest(), 'result': 'valid'}
    assert client.put(url, headers=headers, json=outcome).status_code == 403

    signin = client.post('/user/signin', data={
        'username': 'reporter', 'password': app_module.config['NOTIF']['master_pass'],
    })
    assert signin.status_code == 200
    fink_headers = {'Authorization': 'Bearer ' + signin.json()['access_token']}
    assert client.put(url, headers=fink_headers, json=outcome).status_code == 204
    assert client.get(url, headers=headers).json() == outcome

    updated = {'notification_count': 15, 'filter': {'expression': 'rb >= 0.98'}}
    assert client.put(SETTINGS, headers=headers, json=updated).json() == updated
    assert client.get(url, headers=headers).json() == {'result': 'pending'}
    assert client.put(SETTINGS, headers=headers, json=DEFAULTS).status_code == 200
    assert client.get(url, headers=headers).json() == {'result': None}


def test_sqlite_settings_add_table_and_update_existing_record(tmp_path, monkeypatch):
    from sqlmodel import create_engine
    from database.sqlalchemy import Base, FilterValidationRecord, NotificationSettingsRecord

    engine = create_engine(f'sqlite:///{tmp_path / "settings.sqlite"}')
    monkeypatch.setattr(Base, 'engine', engine)
    try:
        Base.metadata.create_all(engine)
        assert NotificationSettingsRecord.load('demo') == {}
        NotificationSettingsRecord.store('demo', {'notification_count': 15})
        NotificationSettingsRecord.store('demo', {'notification_count': 0, 'filter': {}})
        assert NotificationSettingsRecord.load('demo') == {'notification_count': 0, 'filter': {}}
        assert NotificationSettingsRecord.load('other') == {}
        FilterValidationRecord.store('demo', {'result': 'analysis'})
        assert FilterValidationRecord.load('demo') == {'result': 'analysis'}
        assert NotificationSettingsRecord.load('demo')['notification_count'] == 0
    finally:
        engine.dispose()
