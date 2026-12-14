from datetime import datetime, timezone

from fastapi.testclient import TestClient
import httpx
import pytest

from app.main import create_app


URL = '/api/admin/identities'
PRIMARY = 'a9296b51-cd9a-4e84-a7f0-751e87c570b3'
SPARE = '452290fc-f5fe-4c3b-99db-23aca9b1af38'
NOW = 1800000000
DAY = 86400


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / 'notify.db', 'x' * 40, 'strong-password', False)
    app.state.settings.save('collector', {'identity_id': PRIMARY, 'api_key': 'test-private-key'})
    with app.state.store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('author','abc',1)")
    with TestClient(app) as client:
        yield client


def login(client):
    client.headers['X-CSRF-Token'] = client.post('/api/login', json={'password': 'strong-password'}).json()['csrf']


def mock_dtk(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))


def ok(data):
    return httpx.Response(200, json={'success': True, 'data': data, 'error': None})


def profile(expires, identity=PRIMARY):
    return {'id': identity, 'state': 'active', 'platform': 'douyin', 'authenticated': True,
            'session': {'verdict': 'ok', 'cookie': 'private-value'}, 'note': 'private-note',
            'last_used_at': datetime.fromtimestamp(NOW - 100, timezone.utc).isoformat(),
            'expires_at': datetime.fromtimestamp(expires, timezone.utc).isoformat() if expires else None}


def test_requires_admin_csrf_and_opt_in(client, monkeypatch):
    assert client.get(URL).status_code == 401
    login(client)
    assert client.get(URL).json()['enabled'] is False
    assert client.put(URL, json={'enabled': True}, headers={'X-CSRF-Token': 'bad'}).status_code == 403
    from app.identities import sample
    mock_dtk(monkeypatch, lambda request: pytest.fail('unexpected identity check'))
    state = client.app.state
    assert sample(state.store, state.settings, NOW) == ({}, {})


def test_live_probe_and_incremental_expiry_reminders(client, monkeypatch):
    login(client)
    assert client.put(URL, json={'enabled': True}).is_success
    from app.identities import sample
    state = client.app.state
    calls = []

    def handler(request):
        calls.append(request.url.path)
        params = request.url.params
        if request.url.path == '/api/v1/admin/identities':
            assert params['identity_id'] == PRIMARY
            return ok([profile(NOW + 7 * DAY)])
        assert request.url.path == '/api/v1/douyin/user/posts'
        assert params['identity'] == PRIMARY and params['sec_user_id'] == 'abc'
        assert params['refresh'] == 'true' and params['count'] == '1'
        return ok({'items': [], 'has_more': False})

    mock_dtk(monkeypatch, handler)
    values, issues = sample(state.store, state.settings, NOW)
    assert len(issues) == 1 and '7 天' in next(iter(issues.values()))
    assert values['rows'][0]['status'] == '正常'
    assert len(calls) == 2
    assert sample(state.store, state.settings, NOW+30)[1] == issues
    from app.monitor import observe
    snapshot = observe(state.store, state.settings, NOW+45, probes=lambda *_: {})
    assert snapshot['values']['identity'] == values
    assert issues.keys() <= snapshot['issues'].keys()
    assert len(calls) == 2
    for days, expected in [(4, 2), (6, 3), (7, 4)]:
        values, new = sample(state.store, state.settings, NOW + DAY * days)
        assert issues.keys() < new.keys() and len(new) == expected
        issues = new
    assert values['rows'][0]['status'] == '已过期'
    assert values['rows'][0]['last_used_at'] == NOW - 100
    assert values['rows'][0]['expires_at'] == NOW + 7 * DAY
    assert 'private' not in client.get(URL).text
    assert 'private' not in str(state.store.all('SELECT * FROM monitor_state'))
    assert not state.store.all('SELECT id FROM videos')
    assert state.store.one('SELECT initialized FROM authors')['initialized'] == 0


def test_no_expiry_guess_or_probe_of_disabled_author(client, monkeypatch):
    login(client)
    assert client.put(URL, json={'enabled': True}).is_success
    from app.identities import sample
    state = client.app.state
    with state.store.connect() as db:
        db.execute("UPDATE authors SET enabled=0")

    def handler(request):
        assert request.url.path == '/api/v1/admin/identities'
        return ok([profile(None)])

    mock_dtk(monkeypatch, handler)
    values, issues = sample(state.store, state.settings, NOW)
    assert values['rows'][0]['expires_at'] is None
    assert '未验证' in values['rows'][0]['status']
    assert not issues
    state.settings.save('collector', {'base_url': 'https://changed.example'})
    mock_dtk(monkeypatch, lambda _: pytest.fail('configuration belongs to a different DTK service'))
    assert sample(state.store, state.settings, NOW + DAY) == ({}, {})


@pytest.mark.parametrize('ids', [[PRIMARY], [SPARE, SPARE], ['not-an-id'], []])
def test_switch_requires_distinct_authorized_backups(client, ids):
    login(client)
    assert client.put(URL, json={'enabled': True, 'auto_switch': True, 'backups': ids}).status_code == 422


@pytest.mark.parametrize('code,switch', [('IDENTITY_LOGIN_REQUIRED', True), ('RATE_LIMITED', False),
                                         ('UPSTREAM_RISK_CONTROL', False), ('IDENTITY_POOL_EXHAUSTED', False),
                                         ('FORBIDDEN_SCOPE', False)])
def test_only_confirmed_login_failure_switches_to_verified_backup(client, monkeypatch, code, switch):
    from app import integrations, identities
    login(client)
    assert client.put(URL, json={'enabled': True, 'auto_switch': True, 'backups': [SPARE]}).is_success
    state = client.app.state
    calls = []

    def handler(request):
        params = request.url.params
        if request.url.path == '/api/v1/admin/identities':
            return ok([profile(None, params['identity_id'])])
        identity = params['identity']
        if not params.get('refresh'):
            calls.append(identity)
            if identity == PRIMARY:
                return httpx.Response(503, json={'success': False, 'error': {'code': code, 'message': 'private'}})
        return ok({'items': [], 'has_more': False})

    mock_dtk(monkeypatch, handler)
    for when in (NOW, NOW+30):
        identities.sample(state.store, state.settings, when)
    options = {**state.settings.get('collector'), '_store': state.store}
    author = state.store.one('SELECT * FROM authors')
    if switch:
        assert integrations.fetch_posts(author, options) == []
        assert integrations.fetch_posts(author, options) == []
        assert calls == [PRIMARY, SPARE, SPARE]
        assert client.get(URL).json()['active'] == SPARE
    else:
        with pytest.raises(integrations.IntegrationError):
            integrations.fetch_posts(author, options)
        assert calls == [PRIMARY]
    assert state.settings.get('collector')['identity_id'] == PRIMARY


def test_revoking_policy_during_live_check_discards_response(client, monkeypatch):
    from app.identities import sample
    login(client)
    state = client.app.state
    assert client.put(URL, json={'enabled': True, 'backups': [SPARE]}).is_success

    def handler(request):
        if request.url.path == '/api/v1/admin/identities':
            assert client.put(URL, json={'enabled': False}).is_success
            return ok([profile(None)])
        pytest.fail('authorization was revoked before probing')

    mock_dtk(monkeypatch, handler)
    assert sample(state.store, state.settings, NOW) == ({}, {})
    assert client.get(URL).json()['rows'] == []
