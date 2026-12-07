"""Independent API smoke tests; every test gets a fresh mock database."""
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent
OID = 'ZTF17aabvfza'


def upload(client, headers, **extra):
    with (FIXTURES / 'test_curve.png').open('rb') as curve, (FIXTURES / 'test_cutout.png').open('rb') as cutout:
        return client.post('/images/upload', headers=headers,
                           params={'ztf_id': OID, 'candid_id': '123'},
                           data={'description': 'Fixture description', **extra},
                           files={'image1': curve, 'image2': cutout})


def test_user_create(client):
    from models.mongo import User

    async def registered_user():
        return await User.find_one(User.name == 'beta')

    response = client.post('/user/signup', json={'name': 'beta', 'password': 'testpwd'})
    assert response.status_code == 200
    user = client.portal.call(registered_user)
    assert user.password != 'testpwd'


def test_login(client, headers):
    assert headers['Authorization'].startswith('Bearer ')


def test_duplicate_registration(client, headers):
    assert client.post('/user/signup', json={'name': 'reporter', 'password': 'other'}).status_code == 409


@pytest.mark.parametrize('username,password,status', [('reporter', 'wrong', 401), ('missing', 'wrong', 404)])
def test_login_failure(client, headers, username, password, status):
    response = client.post('/user/signin', data={'username': username, 'password': password})
    assert response.status_code == status
    assert 'access_token' not in response.json()


def test_notification(client, headers, tmp_path):
    response = upload(client, headers)
    assert response.status_code == 200
    assert response.json()['message'] == 'Images uploaded successfully'
    identifier = response.json()['id']
    # The original fixtures were named after the server's reversed upload slots.
    assert (tmp_path / 'static' / f'{identifier}_curve.png').read_bytes() == (FIXTURES / 'test_cutout.png').read_bytes()
    assert (tmp_path / 'static' / f'{identifier}_cutout.png').read_bytes() == (FIXTURES / 'test_curve.png').read_bytes()


def test_existing_fink_notification_opens_correct_images(client, headers, tmp_path):
    from datetime import datetime
    from bs4 import BeautifulSoup
    from models.mongo import ImageDocument

    now = datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S.%f')

    async def insert_legacy_card():
        card = ImageDocument(user='reporter', ztf_id=OID, description='UTC: ' + now)
        await card.insert()
        return str(card.id)

    card_id = client.portal.call(insert_legacy_card)
    static = tmp_path / 'static'
    (static / f'{card_id}_curve.png').write_bytes((FIXTURES / 'test_curve.png').read_bytes())
    (static / f'{card_id}_cutout.png').write_bytes((FIXTURES / 'test_cutout.png').read_bytes())
    client.cookies.set('access_token', headers['Authorization'])
    page = BeautifulSoup(client.get('/').text, 'html.parser')
    assert page.select_one('#tiles img[alt="Light curve"]')['src'] == f'static/{card_id}_cutout.png'
    assert page.select_one('#tiles img[alt="Cutout"]')['src'] == f'static/{card_id}_curve.png'


def test_mark_anomaly(client, headers):
    response = client.post('/reaction/new', headers=headers, json={'ztf_id': OID, 'candid_id': '123', 'tag': 'ANOMALY'})
    assert response.status_code == 200
    rows = client.get('/reaction/').json()
    assert len(rows) == 1
    assert rows[0]['user'] == 'reporter'
    assert rows[0]['tag'] == 'ANOMALY'
    assert rows[0]['candid_id'] == '123'
    assert rows[0]['changed_at']


def test_delete_image(client, headers):
    identifier = upload(client, headers).json()['id']
    assert client.delete(f'/images/{identifier}', headers=headers).status_code == 200
    assert client.delete(f'/images/{identifier}', headers=headers).status_code == 404


def test_reaction_export_groups_admin_and_reporter_separately(client, headers, app_module):
    from models.mongo import User

    async def add_admin_data():
        await User(name='admin', password='unused').insert()
        await app_module.reactions.record_label('admin', OID, '234', 'NOT ANOMALY', '2026-01-02')

    client.portal.call(add_admin_data)
    response = client.post('/reaction/new', headers=headers, json={'ztf_id': OID, 'candid_id': '123', 'tag': 'ANOMALY'})
    assert response.status_code == 200
    rows = {row['model_name']: row for row in client.get('/all_users_reactions').json()}
    assert rows['admin']['positive'] == []
    assert rows['admin']['negative'] == [{'ztf_id': OID, 'candid_id': '234'}]
    assert rows['admin']['reactions'] == ['NOT ANOMALY']
    assert rows['reporter']['positive'] == [{'ztf_id': OID, 'candid_id': '123'}]


def test_settings_counts_only_own_reactions_including_for_admin(client, headers):
    from bs4 import BeautifulSoup

    def settings_total():
        page = BeautifulSoup(client.get('/').text, 'html.parser')
        return int(page.select_one('#Settings #account-reaction-count').get_text())

    label = {'ztf_id': OID, 'candid_id': '123', 'tag': 'ANOMALY'}
    assert client.post('/reaction/new', headers=headers, json=label).json()['created']
    credentials = {'username': 'admin', 'password': 'test-password'}
    assert client.post('/user/signup', json={'name': 'admin', 'password': credentials['password']}).is_success
    admin = {'Authorization': 'Bearer ' + client.post('/user/signin', data=credentials).json()['access_token']}
    client.cookies.set('access_token', admin['Authorization'])
    assert settings_total() == 0
    assert client.post('/reaction/new', headers=admin, json=label).json()['created']
    label['tag'] = 'NOT ANOMALY'
    assert not client.post('/reaction/new', headers=admin, json=label).json()['created']
    assert settings_total() == 1


def test_unauthenticated_writes_are_rejected(client):
    assert client.post('/reaction/new', json={'ztf_id': OID, 'tag': 'ANOMALY'}).status_code == 401
    assert upload(client, {}).status_code == 401


def test_home_anonymous(client):
    response = client.get('/')
    assert response.status_code == 200
    assert 'id="tns-form"' not in response.text


def test_logout_clears_login_cookie(client, headers):
    client.cookies.set('access_token', headers['Authorization'])
    response = client.post('/user/logout')
    assert response.status_code == 200
    assert 'access_token=""' in response.headers['set-cookie']


def test_logged_in_home_preserves_token_and_shows_fresh_card(client, headers):
    import datetime
    import json
    import re
    from bs4 import BeautifulSoup
    now = datetime.datetime.utcnow().strftime('%Y-%m-%d %H:%M:%S.%f')
    assert upload(client, headers, description='UTC: ' + now).status_code == 200
    client.cookies.set('access_token', headers['Authorization'])
    response = client.get('/')
    soup = BeautifulSoup(response.text, 'html.parser')
    assert len(soup.select('#tiles .tile')) == 1
    assert soup.select_one('#tns-form')['data-user'] == 'reporter'
    assert soup.select_one('#tns-destination')['name'] == 'environment'
    assert soup.select_one('#tns-confirm').has_attr('required')
    match = re.search(r'const token_ = (.+);', response.text)
    assert json.loads(match.group(1)) == headers['Authorization']


@pytest.mark.parametrize('description', ['No timestamp', 'UTC: 2020-01-01 00:00:00.000'])
def test_old_or_undated_cards_are_hidden(client, headers, description):
    from bs4 import BeautifulSoup
    assert upload(client, headers, description=description).status_code == 200
    client.cookies.set('access_token', headers['Authorization'])
    assert not BeautifulSoup(client.get('/').text, 'html.parser').select('#tiles .tile')


def test_account_display_period_can_reveal_and_hide_an_existing_card(client, headers):
    from datetime import datetime, timedelta
    from bs4 import BeautifulSoup

    def page(authorization):
        client.cookies.set('access_token', authorization)
        return BeautifulSoup(client.get('/').text, 'html.parser')

    url = '/user/notification-settings/display'
    timestamp = (datetime.utcnow() - timedelta(days=9)).strftime('%Y-%m-%d %H:%M:%S.%f')
    assert upload(client, headers, description='UTC: ' + timestamp).status_code == 200
    original = page(headers['Authorization'])
    assert original.select_one('#notification-display-days')['value'] == '10'
    assert original.select_one('#tiles')['data-columns'] == '2'
    assert original.select_one('#tiles .tile')['data-ztf-id'] == OID
    assert client.put(url, headers=headers, json={'days': 7}).status_code == 204
    assert page(headers['Authorization']).select_one('#tiles')['data-columns'] == '2'
    assert client.put(url, headers=headers, json={'days': 7, 'columns': 4}).status_code == 422
    assert client.put(url, headers=headers, json={'days': 7, 'columns': 3}).status_code == 204
    # A selection update from an older client must preserve the display period.
    assert client.put('/user/notification-settings', headers=headers, json={'notification_count': 3}).is_success
    shortened = page(headers['Authorization'])
    assert shortened.select_one('#notification-display-days')['value'] == '7'
    assert shortened.select_one('#tiles')['data-columns'] == '3'
    assert shortened.select_one('#notification-display-columns option[selected]')['value'] == '3'
    assert not shortened.select('#tiles .tile')

    assert client.post('/user/signup', json={'name': 'other', 'password': 'example'}).is_success
    token = client.post('/user/signin', data={'username': 'other', 'password': 'example'}).json()['access_token']
    other = page('Bearer ' + token)
    assert other.select_one('#notification-display-days')['value'] == '10'
    assert other.select_one('#tiles')['data-columns'] == '2'
    assert client.put(url, headers=headers, json={'days': 14, 'columns': 1}).status_code == 204
    expanded = page(headers['Authorization'])
    assert expanded.select_one('#notification-status').get_text(strip=True) == '1 notification'
    assert expanded.select_one('#tiles .tile')['data-ztf-id'] == OID
    assert expanded.select_one('#tiles')['data-columns'] == '1'
    assert client.get('/user/notification-settings', headers=headers).json()['notification_count'] == 3


def test_duplicate_history_rows_can_be_selected_individually(client, headers):
    from models.mongo import reaction
    from tests.test_known_regressions import insert
    from bs4 import BeautifulSoup

    first, second = [
        insert(client, reaction, user='reporter', ztf_id=OID, candid_id='123', tag='ANOMALY')
        for _ in range(2)
    ]
    payload = {'ztf_id': OID, 'candid_id': '123', 'tag': 'NOT ANOMALY'}
    assert client.post('/reaction/new', headers=headers, json=payload).status_code == 409
    client.cookies.set('access_token', headers['Authorization'])
    page = BeautifulSoup(client.get('/').text, 'html.parser')
    row_script = page.find(id=second + '_change').find_next('script').string
    change = row_script.split(second + '_change', 1)[1]
    assert f"fetch('/reaction/{second}'" in change and "method: 'PUT'" in change
    assert client.put('/reaction/' + second, headers=headers, json={'tag': payload['tag']}).status_code == 200
    labels = {row['_id']: row['tag'] for row in client.get('/reaction/').json()}
    assert labels == {first: 'ANOMALY', second: 'NOT ANOMALY'}


def test_bundled_scripts_take_precedence_over_persistent_image_storage(client, tmp_path):
    js = tmp_path / 'static' / 'assets' / 'js'
    js.mkdir(parents=True)
    bundled = Path(__file__).resolve().parents[1] / 'src' / 'anomaly' / 'web_js'
    for filename in ('main.js', 'tns.js', 'notification-viewer.js', 'notification-settings.js'):
        (js / filename).write_bytes(b'old script')
        response = client.get('/static/assets/js/' + filename)
        assert response.status_code == 200
        assert response.content == (bundled / filename).read_bytes()
        assert (js / filename).read_bytes() == b'old script'
    (tmp_path / 'static' / '123_curve.png').write_bytes(b'previously uploaded image')
    assert client.get('/static/123_curve.png').content == b'previously uploaded image'


def test_empty_volume_serves_release_styles_fonts_and_images(client, tmp_path):
    for path in ('assets/css/main.css', 'assets/css/workspace.css', 'assets/css/images/bg.jpg', 'assets/webfonts/fa-solid-900.woff2',
                 'images/fink.jpg'):
        response = client.get('/static/' + path)
        assert response.status_code == 200 and response.content
    custom = tmp_path / 'static' / 'images' / 'fink.jpg'
    custom.parent.mkdir()
    custom.write_bytes(b'custom site logo')
    assert client.get('/static/images/fink.jpg').content == custom.read_bytes()


def test_tls_uses_matching_key_and_chain_with_legacy_fallback(app_module, tmp_path):
    mounted = tmp_path / 'mounted'
    local = tmp_path / 'local'
    mounted.mkdir()
    local.mkdir()
    pair = app_module.tls_files
    assert pair(mounted, local) == {}
    (mounted / 'privkey.pem').touch()
    (local / 'fullchainl.pem').touch()
    assert pair(mounted, local) == {}
    (local / 'privkey.pem').touch()
    assert pair(mounted, local)['ssl_certfile'] == str(local / 'fullchainl.pem')
    (mounted / 'fullchain.pem').touch()
    assert pair(mounted, local) == {
        'ssl_keyfile': str(mounted / 'privkey.pem'), 'ssl_certfile': str(mounted / 'fullchain.pem'),
    }
