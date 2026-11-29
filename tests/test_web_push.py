from base64 import urlsafe_b64encode
from datetime import datetime, timedelta
import json
from queue import Empty, Queue
import time

from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
import pytest

from tests.test_main import upload
from web_push import PushStore, PushSubscription, WebPush, validate_endpoint


PREFIX = '/user/web-push'


def base64url(value):
    return urlsafe_b64encode(value).decode().rstrip('=')


def subscription(endpoint='https://fcm.googleapis.com/fcm/send/test-device'):
    receiver = ec.generate_private_key(ec.SECP256R1())
    return PushSubscription(endpoint=endpoint, keys={
        'auth': base64url(b'a' * 16),
        'p256dh': base64url(receiver.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)),
    })


@pytest.fixture
def push_client(monkeypatch, request, tmp_path):
    key = ec.generate_private_key(ec.SECP256R1())
    monkeypatch.setenv('WEB_PUSH_VAPID_PRIVATE_KEY', base64url(key.private_numbers().private_value.to_bytes(32, 'big')))
    monkeypatch.setenv('WEB_PUSH_VAPID_SUBJECT', 'mailto:operator@example.org')
    monkeypatch.setenv('WEB_PUSH_DB_PATH', str(tmp_path / 'private' / 'web-push.sqlite3'))
    calls = Queue()

    def fake_send(_push, claimed):
        calls.put(dict(claimed))
        return 201

    monkeypatch.setattr(WebPush, 'send', fake_send)
    client = request.getfixturevalue('client')
    headers = request.getfixturevalue('headers')
    return client, headers, calls


def test_push_goes_to_the_card_owner_after_storage(push_client, tmp_path):
    client, headers, calls = push_client
    first = subscription()
    second = subscription('https://web.push.apple.com/mock-safari-subscription')
    assert client.get(PREFIX + '/config').status_code == 401
    public = client.get(PREFIX + '/config', headers=headers).json()['application_server_key']
    assert len(public) == 87
    assert client.post(PREFIX + '/subscriptions', headers=headers, json=first.model_dump()).status_code == 201

    assert client.post('/user/signup', json={'name': 'another', 'password': 'fixture'}).status_code == 200
    token = client.post('/user/signin', data={'username': 'another', 'password': 'fixture'}).json()['access_token']
    other = {'Authorization': 'Bearer ' + token}
    assert client.post(PREFIX + '/subscriptions', headers=other, json=second.model_dump()).status_code == 201
    first_device = PREFIX + '/subscriptions/' + first.identifier
    assert client.get(first_device, headers=other).json() == {'subscribed': False}
    assert client.delete(first_device, headers=other).status_code == 204
    assert client.get(first_device, headers=headers).json() == {'subscribed': True}

    response = upload(client, headers, description='UTC: ' + datetime.utcnow().isoformat(sep=' '))
    assert response.status_code == 200
    card_id = response.json()['id']
    delivered = calls.get(timeout=3)
    assert delivered['owner'] == 'reporter'
    assert delivered['pending'] == card_id
    assert json.loads(delivered['subscription']) == first.model_dump()
    assert (tmp_path / 'static' / f'{card_id}_curve.png').is_file()
    assert client.delete(first_device, headers=headers).status_code == 204
    assert client.get(first_device, headers=headers).json() == {'subscribed': False}


def test_hidden_and_unsaved_cards_do_not_queue_push(push_client, monkeypatch):
    from routes.upload import images

    client, headers, calls = push_client
    assert client.post(PREFIX + '/subscriptions', headers=headers, json=subscription().model_dump()).status_code == 201
    old = datetime.utcnow() - timedelta(days=8)
    assert upload(client, headers, description='UTC: ' + old.isoformat(sep=' ')).status_code == 200

    async def refuse_write(*args, **kwargs):
        raise OSError('Fixture storage failure.')

    monkeypatch.setattr(images, 'save', refuse_write)
    recent = datetime.utcnow().isoformat(sep=' ')
    assert upload(client, headers, description='UTC: ' + recent).status_code == 500
    with pytest.raises(Empty):
        calls.get(timeout=0.25)


@pytest.mark.parametrize('endpoint', [
    'http://fcm.googleapis.com/fcm/send/test',
    'https://push.example.org/unsupported',
    'https://127.0.0.1/test',
    'https://fcm.googleapis.com:8080/fcm/send/test',
    'https://credential@web.push.apple.com/invalid',
    'https://fcm.googleapis.com.example.org/test',
])
def test_push_subscription_endpoint_requires_a_known_https_provider(endpoint):
    with pytest.raises(ValueError):
        validate_endpoint(endpoint)


def test_queue_survives_restart_and_does_not_lose_a_newer_card(tmp_path):
    path = tmp_path / 'push.sqlite3'
    device = subscription()
    store = PushStore(path)
    store.subscribe('owner', device)
    store.enqueue('owner', 'first')
    store = PushStore(path)
    now = time.time()
    first = store.claim(now)
    assert first['pending'] == 'first'
    assert store.claim(now) is None

    store.finish(first, 503, now)
    assert store.claim(now + 29) is None
    retry = store.claim(now + 31)
    assert retry['pending'] == 'first'
    assert retry['attempts'] == 1

    store.enqueue('owner', 'second')
    store.finish(retry, 201, now + 32)
    second = store.claim(now + 33)
    assert second['pending'] == 'second'
    store.finish(second, 410, now + 34)
    assert not store.subscribed('owner', device.identifier)


def test_push_manifest_and_worker_have_root_scope(client):
    manifest = client.get('/manifest.webmanifest')
    assert manifest.headers['content-type'].startswith('application/manifest+json')
    assert manifest.json()['start_url'] == '/'
    assert manifest.json()['scope'] == '/'
    assert manifest.json()['display'] == 'standalone'
    worker = client.get('/notification-worker.js')
    assert worker.headers['content-type'].startswith('application/javascript')
    assert '/#notifications' in worker.text
