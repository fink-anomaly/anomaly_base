"""Telegram may be unavailable while the FastAPI application serves the cabinet."""

import asyncio
from contextlib import asynccontextmanager
from copy import deepcopy
from queue import Queue
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import aiohttp
from aiohttp_socks import ProxyConnectionError
import pytest
import requests

import telegram_status
from tests.test_main import upload


WEBHOOK_URL = 'https://example.invalid/telegram-webhook'


@pytest.mark.parametrize(('result', 'feedback'), [
    (requests.ConnectTimeout('private diagnostic'), 'Could not confirm'),
    (requests.ReadTimeout('private diagnostic'), 'Could not confirm'),
    (503, 'Could not confirm'),
    (401, 'Check your username and password'),
    (200, 'successfully linked'),
])
def test_account_link_has_bounded_request_and_safe_reply(app_module, monkeypatch, result, feedback):
    monkeypatch.setitem(app_module.config['SERVER'], 'domen', 'example.invalid')
    monkeypatch.setitem(app_module.users, 42, {'name': 'alice'})
    post = Mock()
    if isinstance(result, Exception):
        post.side_effect = result
    else:
        post.return_value = SimpleNamespace(status_code=result, text='private diagnostic')
    reply = Mock()
    monkeypatch.setattr(app_module.requests, 'post', post)
    monkeypatch.setattr(app_module, 'send_bot_message', reply)

    app_module.save_password(SimpleNamespace(text='test-password', from_user=SimpleNamespace(id=42)))

    post.assert_called_once_with(
        'https://example.invalid:443/user/connect',
        json={'name': 'alice', 'password': 'test-password', 'tg_id': '42'},
        timeout=(5, 10), allow_redirects=False,
    )
    reply.assert_called_once()
    chat, message = reply.call_args.args
    assert chat == 42 and feedback in message
    assert 'private diagnostic' not in message and 'test-password' not in message


def upload_account_card(client, username, telegram_id):
    credentials = {'name': username, 'password': 'fixture-password', 'tg_id': str(telegram_id)}
    assert client.post('/user/signup', json=credentials).status_code == 200
    signin = client.post('/user/signin', data={'username': username, 'password': credentials['password']})
    assert signin.status_code == 200
    headers = {'Authorization': 'Bearer ' + signin.json()['access_token']}
    response = upload(client, headers)
    assert response.status_code == 200
    return response.json(), headers


def feedback_data(action, card):
    data = f"v2:{action}:{card['id']}:{card['telegram_feedback_key']}"
    assert len(data.encode()) <= 64
    return data


def select_telegram_card(client, app_module, data, telegram_id=123, message_id=1):
    return client.post('/telegram-webhook', headers={
        'X-Telegram-Bot-Api-Secret-Token': app_module.settings.TELEGRAM_WEBHOOK_SECRET,
    }, json={'callback_query': {
        'id': f'fixture-{message_id}', 'from': {'id': telegram_id},
        'message': {'chat': {'id': telegram_id}, 'message_id': message_id}, 'data': data,
    }})


@pytest.fixture
def telegram_client(app_module, app_client, monkeypatch, request):
    monkeypatch.setitem(app_module.config['SERVER'], 'init_bot', 'true')
    monkeypatch.setitem(app_module.config['SERVER'], 'domen', 'example.invalid')
    proxy = getattr(request, 'param', None)
    if proxy:
        config = deepcopy(app_module.config)
        config.read_string(f'[SERVER]\nbot_proxy = {proxy}')
        monkeypatch.setattr(app_module, 'config', config)
    monkeypatch.setattr(telegram_status, 'CHECK_INTERVAL', 0)
    connector = Mock()
    create_connector = Mock(return_value=connector)
    monkeypatch.setattr(telegram_status.ProxyConnector, 'from_url', create_connector)
    requests = Queue()
    responses = asyncio.Queue()
    closed = Mock()

    @asynccontextmanager
    async def post(url, **options):
        requests.put((url.rsplit('/', 1)[-1], options))
        response = await responses.get()
        if isinstance(response, Exception):
            raise response
        status, payload = response

        async def json():
            if isinstance(payload, ValueError):
                raise payload
            return payload

        yield SimpleNamespace(status=status, json=json)

    @asynccontextmanager
    async def session(*, timeout, **options):
        assert timeout.total == 10
        assert options == ({'connector': connector} if proxy else {})
        try:
            yield SimpleNamespace(post=post)
        finally:
            closed()

    monkeypatch.setattr(telegram_status.aiohttp, 'ClientSession', session)
    with app_client as client:
        def reply(response):
            client.portal.call(responses.put, response)

        yield client, requests, reply
    # Shutdown cancels the background task even when Telegram is still in flight.
    closed.assert_called_once()
    if proxy:
        create_connector.assert_called_once_with(proxy, rdns=True)
    else:
        create_connector.assert_not_called()


def test_slow_registration_does_not_delay_startup_and_warning_clears(telegram_client, app_module):
    client, requests, reply = telegram_client
    method, options = requests.get(timeout=3)
    assert method == 'setWebhook'
    assert options == {
        'data': {'url': WEBHOOK_URL, 'secret_token': app_module.settings.TELEGRAM_WEBHOOK_SECRET},
        'allow_redirects': False,
    }
    assert client.get('/version').status_code == 200
    assert telegram_status.CHECKING in client.get('/').text

    reply(asyncio.TimeoutError('secret in exception URL'))
    assert requests.get(timeout=3)[0] == 'setWebhook'
    for url in ('/', '/auth/login'):
        response = client.get(url)
        assert response.status_code == 200
        assert telegram_status.REGISTRATION_ERROR in response.text
        assert 'secret in exception URL' not in response.text

    reply((200, {'ok': True, 'result': True}))
    assert requests.get(timeout=3)[0] == 'getWebhookInfo'
    assert 'id="telegram-warning"' not in client.get('/').text

    reply(aiohttp.ClientConnectionError('secret in exception URL'))
    assert requests.get(timeout=3)[0] == 'getWebhookInfo'
    assert telegram_status.CHECK_ERROR in client.get('/').text
    assert client.get('/version').status_code == 200

    reply((200, {'ok': True, 'result': {'url': 'https://another.example/telegram-webhook'}}))
    assert requests.get(timeout=3)[0] == 'getWebhookInfo'
    assert telegram_status.WRONG_WEBHOOK in client.get('/').text

    reply((200, {'ok': True, 'result': {'url': WEBHOOK_URL}}))
    assert requests.get(timeout=3)[0] == 'getWebhookInfo'
    assert 'id="telegram-warning"' not in client.get('/').text


@pytest.mark.parametrize('bad_response', [
    (200, {'ok': False}), (403, {'ok': True, 'result': True}), (200, None),
    (200, ValueError('invalid JSON')), (200, {'ok': True, 'result': False}),
])
def test_rejected_registration_retries_without_stopping_cabinet(telegram_client, bad_response):
    client, requests, reply = telegram_client
    assert requests.get(timeout=3)[0] == 'setWebhook'
    reply(bad_response)
    assert requests.get(timeout=3)[0] == 'setWebhook'
    assert telegram_status.REGISTRATION_ERROR in client.get('/').text
    assert client.get('/version').status_code == 200


@pytest.mark.parametrize('missing', ['secret', 'domain'])
def test_missing_telegram_configuration_leaves_cabinet_online(app_module, monkeypatch, request, missing):
    monkeypatch.setitem(app_module.config['SERVER'], 'init_bot', 'true')
    monkeypatch.setitem(app_module.config['SERVER'], 'domen', 'example.invalid' if missing == 'secret' else '')
    if missing == 'secret':
        monkeypatch.setattr(app_module.settings, 'TELEGRAM_WEBHOOK_SECRET', None)
    session = Mock()
    monkeypatch.setattr(telegram_status.aiohttp, 'ClientSession', session)
    client = request.getfixturevalue('client')
    assert client.get('/version').status_code == 200
    assert telegram_status.CONFIGURATION_ERROR in client.get('/').text
    session.assert_not_called()
    if missing == 'secret':
        assert client.post('/telegram-webhook', json={}).status_code == 503


def test_manually_managed_webhook_makes_no_registration_or_health_calls(app_client, monkeypatch):
    session = Mock()
    monkeypatch.setattr(telegram_status.aiohttp, 'ClientSession', session)
    with app_client as client:
        assert 'id="telegram-warning"' not in client.get('/').text
    session.assert_not_called()


@pytest.mark.parametrize('telegram_client', ['socks5://user:p%40ss@proxy.invalid:1080'], indirect=True)
def test_proxy_failure_retries_and_keeps_homepage_available(telegram_client, app_module):
    client, requests, reply = telegram_client
    assert requests.get(timeout=3)[0] == 'setWebhook'
    assert app_module.telebot.apihelper.proxy == {'https': 'socks5h://user:p%40ss@proxy.invalid:1080'}
    reply(ProxyConnectionError('proxy credentials'))
    assert requests.get(timeout=3)[0] == 'setWebhook'
    page = client.get('/')
    assert page.status_code == 200
    assert telegram_status.REGISTRATION_ERROR in page.text
    assert 'proxy credentials' not in page.text
    reply((200, {'ok': True, 'result': True}))
    assert requests.get(timeout=3)[0] == 'getWebhookInfo'


def test_invalid_proxy_warns_and_does_not_use_direct_telegram(app_client, app_module, monkeypatch):
    monkeypatch.setitem(app_module.config['SERVER'], 'bot_proxy', 'socks5://user:secret@proxy.invalid:no-port')
    monkeypatch.setitem(app_module.config['SERVER'], 'init_bot', 'true')
    session = Mock()
    monkeypatch.setattr(telegram_status.aiohttp, 'ClientSession', session)
    with app_client as client:
        page = client.get('/')
        assert page.status_code == 200
        assert telegram_status.CONFIGURATION_ERROR in page.text
        assert 'proxy.invalid' not in page.text
        assert client.post('/telegram-webhook').status_code == 403
        assert client.post('/telegram-webhook', headers={
            'X-Telegram-Bot-Api-Secret-Token': app_module.settings.TELEGRAM_WEBHOOK_SECRET,
        }).status_code == 503
    session.assert_not_called()


def test_callback_uses_proxy_and_keeps_saved_reaction_on_acknowledgement_failure(app_client, app_module, monkeypatch):
    proxy = 'socks5://proxy.invalid:1080'
    monkeypatch.setitem(app_module.config['SERVER'], 'bot_proxy', proxy)
    calls = []

    @asynccontextmanager
    async def post(url, **options):
        assert options['allow_redirects'] is False
        calls.append((url.rsplit('/', 1)[-1], options))
        if calls[-1][0] == 'answerCallbackQuery':
            raise ProxyConnectionError('proxy credentials')
        yield SimpleNamespace(status=200, json=AsyncMock(return_value={'ok': True}))

    session = Mock()

    @asynccontextmanager
    async def fake_session(url):
        session(url)
        yield SimpleNamespace(post=post)

    monkeypatch.setattr(app_module, 'telegram_session', fake_session)
    with app_client as client:
        card, _headers = upload_account_card(client, 'reporter', 123)
        reaction_ids = set()
        for prefix in ('A', 'A', 'NA'):
            response = select_telegram_card(client, app_module, feedback_data(prefix, card))
            assert response.status_code == 200
            saved = client.portal.call(app_module.reactions.find_with_candid, '123', 'reporter')
            assert saved.tag == ('ANOMALY' if prefix == 'A' else 'NOT ANOMALY')
            reaction_ids.add(saved.id)
        assert len(reaction_ids) == 1
    assert [call.args for call in session.call_args_list] == [('socks5h://proxy.invalid:1080',)] * 3
    assert [call[0] for call in calls] == [
        'answerCallbackQuery', 'editMessageReplyMarkup', 'answerCallbackQuery',
        'answerCallbackQuery', 'editMessageReplyMarkup',
    ]
    assert calls[1][1]['json']['chat_id'] == 123


def test_shared_telegram_chat_keeps_reactions_with_the_owner_of_each_card(client, app_module, monkeypatch):
    bot_call = AsyncMock(return_value={'ok': True})
    link_row = [{'text': 'Open Notifications', 'url': 'https://example.invalid/#notifications'}]

    @asynccontextmanager
    async def session(_proxy):
        yield object()

    monkeypatch.setattr(app_module, 'telegram_session', session)
    monkeypatch.setattr(app_module, 'bot_api_call', bot_call)
    monkeypatch.setitem(app_module.config['SERVER'], 'domen', 'example.invalid')

    first, first_headers = upload_account_card(client, 'model_one', 123)
    second, _second_headers = upload_account_card(client, 'model_two', 123)
    assert first['id'] != second['id']
    assert select_telegram_card(client, app_module, feedback_data('A', first), message_id=1).status_code == 200
    assert select_telegram_card(client, app_module, feedback_data('NA', second), message_id=2).status_code == 200

    read_reaction = app_module.reactions.find_with_candid
    assert client.portal.call(read_reaction, '123', 'model_one').tag == 'ANOMALY'
    assert client.portal.call(read_reaction, '123', 'model_two').tag == 'NOT ANOMALY'

    calls = bot_call.await_args_list
    assert 'model_one' in calls[0].kwargs['data']['text']
    assert 'model_two' in calls[2].kwargs['data']['text']
    for index, card in ((1, first), (3, second)):
        keyboard, notifications = calls[index].kwargs['json']['reply_markup']['inline_keyboard']
        assert [item['callback_data'] for item in keyboard] == [feedback_data('A', card), feedback_data('NA', card)]
        assert notifications == link_row

    assert select_telegram_card(client, app_module, feedback_data('A', second), telegram_id=456).status_code == 200
    assert client.portal.call(read_reaction, '123', 'model_two').tag == 'NOT ANOMALY'
    assert select_telegram_card(client, app_module, 'NA_123_ZTF17aabvfza').status_code == 200
    assert client.portal.call(read_reaction, '123', 'model_one').tag == 'ANOMALY'
    assert client.portal.call(read_reaction, '123', 'model_two').tag == 'NOT ANOMALY'
    assert bot_call.await_args.args[2] == 'editMessageReplyMarkup'
    assert bot_call.await_args.kwargs['json']['reply_markup'] == {'inline_keyboard': [link_row]}

    assert client.delete('/images/' + first['id'], headers=first_headers).status_code == 200
    assert select_telegram_card(client, app_module, feedback_data('NA', first)).status_code == 200
    assert client.portal.call(read_reaction, '123', 'model_one').tag == 'ANOMALY'
    assert 'Mark the object in Anomaly Base' in bot_call.await_args.kwargs['data']['text']

    assert select_telegram_card(client, app_module, feedback_data('A', second)).status_code == 200
    assert client.portal.call(read_reaction, '123', 'model_two').tag == 'ANOMALY'


def test_feedback_rejects_reused_sql_card_id(client, app_module, monkeypatch):
    original = SimpleNamespace(id=42, user='model_one', ztf_id='ZTF17aabvfza', candid_id='123')
    replacement = SimpleNamespace(id=42, user='model_two', ztf_id=original.ztf_id, candid_id=original.candid_id)
    callback = app_module.CallbackQuery(id='fixture', from_user={'id': 123}, message={}, data=feedback_data('A', {
        'id': original.id, 'telegram_feedback_key': app_module.telegram_feedback_key(original),
    }))
    read_card = AsyncMock(return_value=replacement)
    read_reaction = AsyncMock()
    monkeypatch.setattr(app_module, 'ObjectId', int)
    monkeypatch.setattr(app_module.images, 'get', read_card)
    monkeypatch.setattr(app_module.reactions, 'record_label', read_reaction)

    answer, keyboard = client.portal.call(app_module.save_telegram_feedback, callback)

    read_card.assert_awaited_once_with(42)
    read_reaction.assert_not_awaited()
    assert 'Mark the object in Anomaly Base' in answer
    assert keyboard is None


def test_two_first_clicks_compete_for_the_same_card(client, app_module, monkeypatch):
    from models.mongo import reaction
    from pymongo.errors import DuplicateKeyError
    card, _ = upload_account_card(client, 'reviewer', 123)
    collection = reaction.get_motor_collection()
    insert = collection.insert_one
    collisions = []

    async def exercise():
        gate = asyncio.Event()
        attempts = 0
        async def simultaneous_insert(document):
            nonlocal attempts
            attempts += 1
            if attempts == 2:
                gate.set()
            await asyncio.wait_for(gate.wait(), timeout=3)
            try:
                return await insert(document)
            except DuplicateKeyError:
                collisions.append(True)
                raise
        monkeypatch.setattr(collection, 'insert_one', simultaneous_insert)
        def click(action):
            query = app_module.CallbackQuery(id=action, data=feedback_data(action, card),
                                             from_user={'id': 123}, message={})
            return app_module.save_telegram_feedback(query)
        await asyncio.gather(click('A'), click('NA'))
        rows = await reaction.find_all().to_list()
        assert len(rows) == 1
        assert (rows[0].user, rows[0].candid_id) == ('reviewer', '123')
        assert collisions == [True]
    client.portal.call(exercise)


def test_telegram_preserves_historical_duplicates(client, app_module):
    from models.mongo import reaction
    card, _ = upload_account_card(client, 'reviewer', 123)
    async def exercise():
        for tag in ('ANOMALY', 'NOT ANOMALY'):
            await reaction(user='reviewer', ztf_id='ZTF17aabvfza', candid_id='123', tag=tag).insert()
        query = app_module.CallbackQuery(id='fixture', data=feedback_data('A', card),
                                         from_user={'id': 123}, message={})
        message, keyboard = await app_module.save_telegram_feedback(query)
        assert 'reaction history' in message and keyboard is None
        assert sorted(row.tag for row in await reaction.find_all().to_list()) == ['ANOMALY', 'NOT ANOMALY']
    client.portal.call(exercise)


def test_signed_card_without_candidate_preserves_numbered_observation(client, app_module):
    from models.mongo import ImageDocument, reaction
    upload_account_card(client, 'reviewer', 123)
    async def exercise():
        old_card = ImageDocument(user='reviewer', ztf_id='ZTF17aabvfza', description='old card')
        await old_card.insert()
        numbered = reaction(user='reviewer', ztf_id=old_card.ztf_id, candid_id='123', tag='NOT ANOMALY')
        await numbered.insert()
        query = app_module.CallbackQuery(id='fixture', from_user={'id': 123}, message={},
            data=feedback_data('A', {'id': old_card.id, 'telegram_feedback_key': app_module.telegram_feedback_key(old_card)}))
        await app_module.save_telegram_feedback(query)
        rows = await reaction.find_all().to_list()
        assert {row.candid_id: row.tag for row in rows} == {None: 'ANOMALY', '123': 'NOT ANOMALY'}
    client.portal.call(exercise)
