from hashlib import sha256
from unittest.mock import Mock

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
    assert client.put(SETTINGS + '/display', json={'days': 30}).status_code == 401


@pytest.mark.parametrize('days', [0, -1, 2.5, True, '7', 10**20])
def test_invalid_notification_display_period_is_rejected(client, headers, days):
    assert client.put(SETTINGS + '/display', headers=headers, json={'days': days}).status_code == 422


def test_server_validation_is_required_before_fink_reads_an_expression(client, headers, app_module, monkeypatch):
    from routes import users
    from models.mongo import User

    url = SETTINGS + '/validation'
    expression = "objectId LIKE 'ZTF26%' AND rb >= 0.9"
    preferences = {'notification_count': 15, 'filter': {'expression': expression}}
    signin = client.post('/user/signin', data={
        'username': 'reporter', 'password': app_module.config['NOTIF']['master_pass'],
    })
    assert signin.status_code == 200
    fink_headers = {'Authorization': 'Bearer ' + signin.json()['access_token']}

    async def seed_legacy_expression():
        await User.get_motor_collection().update_one(
            {'name': 'reporter'}, {'$set': {'notification_settings': preferences}},
        )

    client.portal.call(seed_legacy_expression)
    assert client.get(SETTINGS, headers=headers).json() == preferences
    unverified = client.get(SETTINGS, headers=fink_headers)
    assert unverified.json() == {'notification_count': 15, 'filter': None}
    assert 'X-Fink-Filter-Validated' not in unverified.headers
    assert client.get(url, headers=headers).json() == {'result': 'needs_validation'}
    outcome = {'expression_hash': sha256(expression.encode()).hexdigest(), 'result': 'valid'}
    assert client.put(url, headers=headers, json=outcome).status_code == 403
    assert client.put(url, headers=fink_headers, json=outcome).status_code == 204
    assert client.get(SETTINGS, headers=fink_headers).json()['filter'] is None

    check = Mock(return_value='valid')
    monkeypatch.setattr(users, 'check_spark_filter', check)
    assert client.put(SETTINGS, headers=headers, json=preferences).json() == preferences
    check.assert_called_once_with(expression, 'reporter')
    verified = client.get(SETTINGS, headers=fink_headers)
    assert verified.json() == preferences
    assert verified.headers['X-Fink-Filter-Validated'] == '1'
    assert client.get(url, headers=headers).json() == outcome

    assert client.put(SETTINGS, headers=headers, json=preferences).status_code == 200
    check.assert_called_once()
    assert client.put(SETTINGS, headers=headers, json=DEFAULTS).status_code == 200
    assert client.get(url, headers=headers).json() == {'result': None}


def test_failed_spark_validation_keeps_previous_preferences(client, headers, monkeypatch):
    from routes import users
    from notification_settings import SparkValidationUnavailable

    previous = {'notification_count': 17, 'filter': {'ztf_years': [2027], 'min_abs_galactic_latitude': None}}
    assert client.put(SETTINGS, headers=headers, json=previous).status_code == 200
    submitted = {'notification_count': 30, 'filter': {'expression': 'ra + 1'}}
    monkeypatch.setattr(users, 'check_spark_filter', Mock(return_value='analysis'))
    response = client.put(SETTINGS, headers=headers, json=submitted)
    assert response.status_code == 422
    assert 'boolean' in response.json()['detail']
    assert client.get(SETTINGS, headers=headers).json() == previous

    monkeypatch.setattr(users, 'check_spark_filter', Mock(side_effect=SparkValidationUnavailable('Spark unavailable.')))
    response = client.put(SETTINGS, headers=headers, json=submitted)
    assert response.status_code == 503
    assert response.json()['detail'] == 'Spark unavailable.'
    assert client.get(SETTINGS, headers=headers).json() == previous


def test_sqlite_settings_add_table_and_update_existing_record(tmp_path, monkeypatch):
    from sqlmodel import create_engine
    from database.sqlalchemy import Base, FilterValidationRecord, NotificationDisplayRecord, NotificationSettingsRecord

    engine = create_engine(f'sqlite:///{tmp_path / "settings.sqlite"}')
    monkeypatch.setattr(Base, 'engine', engine)
    try:
        Base.metadata.create_all(engine)
        assert NotificationDisplayRecord.load('demo') == {}
        NotificationDisplayRecord.store('demo', {'days': 14})
        assert NotificationSettingsRecord.load('demo') == {}
        NotificationSettingsRecord.store('demo', {'notification_count': 15})
        NotificationSettingsRecord.store('demo', {'notification_count': 0, 'filter': {}})
        assert NotificationSettingsRecord.load('demo') == {'notification_count': 0, 'filter': {}}
        assert NotificationSettingsRecord.load('other') == {}
        FilterValidationRecord.store('demo', {'result': 'analysis'})
        assert FilterValidationRecord.load('demo') == {'result': 'analysis'}
        assert NotificationSettingsRecord.load('demo')['notification_count'] == 0
        assert NotificationDisplayRecord.load('demo') == {'days': 14}
    finally:
        engine.dispose()
