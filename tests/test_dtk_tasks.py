import httpx
import pytest

from app import integrations
from app.config import Settings
from app.db import Store
from app.schemas import validate_settings
from app.security import safe_error
from app.service import Service


AUTHOR = {'source_id': 'user-1', 'provider': 'self_hosted'}
TASK_ID = '69842947-77da-4ee8-9175-110a23955f52'
TASK = '/api/v1/tasks/' + TASK_ID
POSTS = '/api/v1/douyin/user/posts'
PAGE = {'has_more': False, 'items': []}


def response(data, status=200):
    return httpx.Response(status, json={'success': True, 'data': data, 'error': None, 'meta': {}})


@pytest.fixture
def clock(monkeypatch):
    elapsed = [0]
    monkeypatch.setattr(integrations, 'monotonic', lambda: elapsed[0])
    monkeypatch.setattr(integrations, 'sleep', lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))
    return elapsed


def install_dtk(monkeypatch, handler):
    client = httpx.Client
    monkeypatch.setattr(httpx, 'Client', lambda **kwargs: client(transport=httpx.MockTransport(handler), **kwargs))


@pytest.mark.parametrize('override,limit', [(None, 90), (12, 12)])
def test_async_budget_and_safe_diagnostic(monkeypatch, clock, tmp_path, override, limit):
    settings = Settings(Store(tmp_path / 'notify.db'), 'a' * 40)
    if override:
        settings.save('collector', validate_settings('collector', {'dtk_timeout_seconds': override}))
    submissions = []
    polls = []

    def handler(request):
        if request.url.path == POSTS:
            submissions.append(request.url.params['wait'])
            return response({'task_id': TASK_ID, 'state': 'queued'}, 202)
        assert request.url.path == TASK
        polls.append(clock[0])
        return response({'task_id': TASK_ID, 'state': 'running'})

    install_dtk(monkeypatch, handler)
    with pytest.raises(integrations.IntegrationError) as error:
        integrations.fetch_posts(AUTHOR, settings.get('collector'))
    assert clock[0] == limit
    assert polls[0] == 0 and len(polls) < limit / 2
    assert submissions == ['0']
    assert '超时' in safe_error(error.value)


@pytest.mark.parametrize('invalid', [0, 301, True, 1.5, '90'])
def test_reject_invalid_timeout(invalid):
    with pytest.raises(ValueError):
        validate_settings('collector', {'dtk_timeout_seconds': invalid})


def test_retry_after_restart_resumes_same_task_without_requeuing(monkeypatch, clock, tmp_path):
    path = tmp_path / 'notify.db'
    store = Store(path)
    settings = Settings(store, 'a' * 40)
    settings.save('collector', {'dtk_timeout_seconds': 2, 'api_key': 'never-log-this-key'})
    monkeypatch.setattr('app.dtk_tasks.time.time', lambda: 100)
    with store.connect() as db:
        author = dict(db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('a','user-1',1) RETURNING *").fetchone())
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path == POSTS:
            return response({'task_id': TASK_ID, 'state': 'queued'}, 202)
        if clock[0] < 2:
            return response({'task_id': TASK_ID, 'state': 'running'})
        return response({'task_id': TASK_ID, 'state': 'done', 'data': PAGE})

    install_dtk(monkeypatch, handler)
    with pytest.raises(integrations.DtkTaskPending):
        Service(store, settings).poll_author(author, integrations.fetch_posts, now=100)
    assert not store.one('SELECT initialized FROM authors')['initialized']
    monkeypatch.setattr('app.dtk_tasks.time.time', lambda: 200)
    store = Store(path)
    service = Service(store, Settings(store, 'a' * 40))
    service.poll_author(author, integrations.fetch_posts, now=200)
    assert paths.count(POSTS) == 1
    assert paths[-1] == TASK
    assert store.one('SELECT initialized, baseline_at, last_polled FROM authors') == {
        'initialized': 1, 'baseline_at': 100, 'last_polled': 100,
    }
    service.poll_author(author, integrations.fetch_posts, now=800)
    assert paths.count(POSTS) == 2


@pytest.mark.parametrize('outcome', ['failed', 'expired'])
def test_network_failure_keeps_media_task_until_confirmed_terminal(monkeypatch, clock, tmp_path, outcome):
    settings = {'base_url': 'http://dtk', '_store': Store(tmp_path / 'notify.db')}
    paths = []

    def handler(request):
        paths.append(request.url.path)
        if request.url.path != TASK:
            if len(paths) > 3:
                return response({'content_id': '123', 'kind': 'video', 'media': {'video': {'url': 'https://cdn.example/v'}}})
            return response({'task_id': TASK_ID, 'state': 'queued'}, 202)
        if len(paths) == 2:
            raise httpx.ReadTimeout('disconnect')
        if outcome == 'expired':
            return httpx.Response(404, json={'success': False, 'error': {'code': 'TASK_NOT_FOUND'}})
        return response({'task_id': TASK_ID, 'state': 'failed', 'error': {'code': 'RATE_LIMITED'}})

    install_dtk(monkeypatch, handler)
    video = {'video_id': '123'}
    with pytest.raises(integrations.DtkTaskPending):
        integrations.refresh_media(video, AUTHOR, settings)
    with pytest.raises(integrations.IntegrationError):
        integrations.refresh_media(video, AUTHOR, settings)
    assert integrations.refresh_media(video, AUTHOR, settings) == 'https://cdn.example/v'
    assert paths == ['/api/v1/douyin/video', TASK, TASK, '/api/v1/douyin/video']


def test_concurrent_submission_is_reserved_per_request(monkeypatch, clock, tmp_path):
    settings = {'base_url': 'http://dtk', '_store': Store(tmp_path / 'notify.db')}
    submitted = []

    def handler(request):
        submitted.append(request.url.params['sec_user_id'])
        if len(submitted) == 1:
            with pytest.raises(integrations.DtkTaskPending):
                integrations.fetch_posts(AUTHOR, settings)
            assert integrations.fetch_posts(dict(AUTHOR, source_id='user-2'), settings) == []
        return response(PAGE)

    install_dtk(monkeypatch, handler)
    assert integrations.fetch_posts(AUTHOR, settings) == []
    assert submitted == ['user-1', 'user-2']
