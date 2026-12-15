import pytest

from app import integrations as api


MIMO = {'model_id': 'mimo-v2.6-flash', 'base_url': 'https://api.xiaomimimo.com/v1'}


def capture(monkeypatch, reasons=('stop',)):
    calls = []
    def request(*args, **kw):
        calls.append(kw['json'].copy())
        reason = reasons[len(calls)-1]
        return 200, {'choices': [{'finish_reason': reason, 'message': {'content': reason}}]}
    monkeypatch.setattr(api, '_json_request', request)
    return calls


@pytest.mark.parametrize('name', ['mimo-v2.6-flash', 'mimo-v2.6-pro', 'mimo-v2.6-pro-ultraspeed'])
def test_mimo_budget_protocol(monkeypatch, name):
    calls = capture(monkeypatch)
    api._completion(dict(MIMO, model_id=name), 'prompt', 'text', 800)
    assert calls[0]['max_completion_tokens'] == 800 and 'max_tokens' not in calls[0]


def test_generic_protocol_unchanged(monkeypatch):
    calls = capture(monkeypatch)
    api._completion(dict(MIMO, model_id='deepseek-chat'), 'prompt', 'text', 800)
    assert calls[0]['max_tokens'] == 800 and 'max_completion_tokens' not in calls[0]
    assert 'thinking' not in calls[0]


def test_full_summary_budget(monkeypatch):
    calls = capture(monkeypatch)
    api.summarize('文'*5689, MIMO, 'prompt')
    assert calls[0]['max_completion_tokens'] == 4096


@pytest.mark.parametrize('enabled', [True, False, None])
def test_mimo_thinking_is_opt_in(monkeypatch, enabled):
    calls = capture(monkeypatch)
    cfg = dict(MIMO) if enabled is None else dict(MIMO, thinking=enabled)
    api.summarize('财经', cfg, 'prompt')
    assert calls[0]['thinking'] == {'type': 'enabled' if enabled else 'disabled'}


def test_only_length_retries_once_with_double_budget(monkeypatch):
    calls = capture(monkeypatch, ['length','stop'])
    assert api.summarize('文', dict(MIMO, max_output_tokens=3200), 'prompt') == 'stop'
    assert [c['max_completion_tokens'] for c in calls] == [3200,6400]
    assert calls[0]['messages'] == calls[1]['messages']


@pytest.mark.parametrize('reasons', [['length','length'], ['content_filter'], ['repetition_truncation']])
def test_does_not_publish_partial_answer(monkeypatch, reasons):
    calls = capture(monkeypatch, reasons)
    with pytest.raises(api.IntegrationError, match=reasons[-1]):
        api.summarize('文', MIMO, 'prompt')
    assert len(calls) == len(reasons)
