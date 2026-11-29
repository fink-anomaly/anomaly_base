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
    {'filter': {'expression': 'objectId IS NOT NULL'}},
    {'username': 'another'},
])
def test_notification_settings_reject_invalid_values(client, headers, preferences):
    assert client.put(SETTINGS, headers=headers, json=preferences).status_code == 422
    assert client.get(SETTINGS, headers=headers).json() == DEFAULTS


def test_notification_settings_require_authentication(client):
    assert client.get(SETTINGS).status_code == 401
    assert client.put(SETTINGS, json=DEFAULTS).status_code == 401


def test_sqlite_settings_add_table_and_update_existing_record(tmp_path, monkeypatch):
    from sqlmodel import create_engine
    from database.sqlalchemy import Base, NotificationSettingsRecord

    engine = create_engine(f'sqlite:///{tmp_path / "settings.sqlite"}')
    monkeypatch.setattr(Base, 'engine', engine)
    try:
        Base.metadata.create_all(engine)
        assert NotificationSettingsRecord.load('demo') == {}
        NotificationSettingsRecord.store('demo', {'notification_count': 15})
        NotificationSettingsRecord.store('demo', {'notification_count': 0, 'filter': {}})
        assert NotificationSettingsRecord.load('demo') == {'notification_count': 0, 'filter': {}}
        assert NotificationSettingsRecord.load('other') == {}
    finally:
        engine.dispose()
