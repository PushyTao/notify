import httpx
import pytest

from app import integrations
from app.config import Settings
from app.db import Store
from app.schemas import validate_settings
from app.security import safe_error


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

    def handler(request):
        if request.url.path == POSTS:
            submissions.append(request.url.params['wait'])
            return response({'task_id': TASK_ID, 'state': 'queued'}, 202)
        assert request.url.path == TASK
        return response({'task_id': TASK_ID, 'state': 'running'})

    install_dtk(monkeypatch, handler)
    with pytest.raises(integrations.IntegrationError) as error:
        integrations.fetch_posts(AUTHOR, settings.get('collector'))
    assert clock[0] == limit
    assert submissions == ['0']
    assert '超时' in safe_error(error.value)


@pytest.mark.parametrize('invalid', [0, 301, True, 1.5, '90'])
def test_reject_invalid_timeout(invalid):
    with pytest.raises(ValueError):
        validate_settings('collector', {'dtk_timeout_seconds': invalid})
