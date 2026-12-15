import pytest
from fastapi.testclient import TestClient

from app.main import create_app
from app.worker import Worker

API = '/api/admin/failover'


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / 'db', 'x' * 40, 'strong-password', False)
    with app.state.store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('作者','a',1)")
        db.execute("INSERT INTO subscribers(email) VALUES('one@example.com')")
        db.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,transcript)
                      VALUES('1',1,'作者',1,'标题','https://example.com','https://example.com/media','原文')""")
        for name in ('primary', 'second', 'third'):
            db.execute('INSERT INTO models(name,base_url,model_id,api_key,enabled) VALUES(?,?,?,?,?)',
                       (name, f'https://{name}.example', name, app.state.settings.encrypt('secret-' + name),
                        name == 'primary'))
    with TestClient(app) as c:
        yield c


def login(c):
    token = c.post('/api/login', json={'password': 'strong-password'}).json()['csrf']
    c.headers['X-CSRF-Token'] = token


def configure(c, ids=(3, 2), enabled=True):
    models = c.get('/api/admin/state').json()['models']
    choices = [{k: models[i - 1][k] for k in ('id', 'base_url', 'model_id')} for i in ids]
    return c.put(API + '/summary', json={'enabled': enabled, 'models': choices})


def process(c, adapter):
    state = c.app.state
    assert Worker(state.store, state.settings, adapter).step('videos')
    return state.store.one('SELECT * FROM videos')


class Unavailable:
    @staticmethod
    def summarize(text, model, prompt):
        if model['model_id'] == 'primary':
            raise RuntimeError('secret-primary')
        if model['model_id'] == 'third':
            return ' '
        return '备用总结' if model['api_key'] == 'secret-second' else ''


def test_primary_failure_never_enables_unspecified_models(client):
    assert client.get(API).status_code == 401
    login(client)
    assert client.get(API).json()['summary']['enabled'] is False
    assert client.put(API + '/summary', json={'enabled': False, 'models': []},
                      headers={'X-CSRF-Token': 'wrong'}).status_code == 403
    assert process(client, Unavailable)['status'] == 'retry'
    attempts = client.get(API).json()['attempts']
    assert [row['model_id'] for row in attempts] == ['primary']
    assert attempts[0]['error'] and 'secret' not in str(attempts)
    assert not client.app.state.store.all('SELECT * FROM deliveries')


def test_fallback_priority_tracks_used_model_and_preserves_primary(client):
    login(client)
    assert configure(client).is_success
    video = process(client, Unavailable)
    assert (video['summary'], video['model_name'], video['status']) == ('备用总结', 'second', 'complete')
    assert client.app.state.store.one('SELECT model_id FROM models WHERE enabled=1')['model_id'] == 'primary'
    assert client.app.state.store.all('SELECT email FROM deliveries') == [{'email': 'one@example.com'}]
    data = client.get(API).json()
    assert data['summary']['model_ids'] == [3, 2]
    assert [(a['stage'], a['model_id'], a['success'], a['fallback']) for a in reversed(data['attempts'])] == [
        ('summary', 'primary', 0, 0), ('summary', 'third', 0, 1), ('summary', 'second', 1, 1)]
    assert 'secret' not in str(data)


def test_reject_invalid_priorities_and_changed_destination(client):
    login(client)
    assert configure(client, []).status_code == 422
    assert configure(client, [1]).status_code == 422
    assert configure(client, [2, 2]).status_code == 422
    assert configure(client, [2]).is_success
    with client.app.state.store.connect() as db:
        db.execute("UPDATE models SET base_url='https://other.example' WHERE id=2")
    assert client.get(API).json()['summary']['model_ids'] == []
    assert process(client, Unavailable)['status'] == 'retry'


def test_turning_off_backup_while_primary_runs_stops_external_call(client):
    login(client)
    assert configure(client, [2]).is_success

    class Disabled:
        @staticmethod
        def summarize(text, model, prompt):
            if model['model_id'] == 'primary':
                assert configure(client, [2], enabled=False).is_success
                raise RuntimeError()
            return '不应发送'

    assert process(client, Disabled)['status'] == 'retry'
    assert len(client.get(API).json()['attempts']) == 1


@pytest.mark.parametrize('backend', ['mimo', 'api'])
def test_remote_failure_reuses_audio_and_switches_to_whisper(client, monkeypatch, backend):
    from pathlib import Path
    from types import SimpleNamespace
    import wave
    from app import integrations

    login(client)
    state = client.app.state
    with state.store.connect() as db:
        db.execute("UPDATE videos SET transcript=''")
    model_id = 'mimo-v2.5-asr' if backend == 'mimo' else 'whisper-1'
    state.settings.save('asr', {'backend': backend, 'model': model_id, 'api_key': 'asr-secret',
                                'language': 'auto', 'base_url': 'https://example.com/v1'})
    assert client.get(API).json()['whisper']['enabled'] is False
    assert client.put(API + '/whisper', json={'enabled': True, 'model': 'tiny'}).is_success
    paths = []

    def extract(media, wav, settings):
        paths.append(wav)
        with wave.open(str(wav), 'wb') as stream:
            stream.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            stream.writeframes(b'\x01\x00' * 16000)

    def unavailable(*args, **kwargs):
        raise integrations.IntegrationError('转写接口暂时不可用')

    class Whisper:
        def transcribe(self, path, language, vad_filter):
            assert Path(path) == paths[0] and language is None
            return iter([SimpleNamespace(text='本地全文')]), None

    monkeypatch.setattr(integrations, '_download_media', lambda url, path, cfg: path.write_bytes(b'media'))
    monkeypatch.setattr(integrations, '_extract_audio', extract)
    monkeypatch.setattr(integrations, '_json_request', unavailable)
    monkeypatch.setattr(integrations, '_whisper', lambda model, cache: Whisper() if model == 'tiny' else None)
    monkeypatch.setattr(integrations, 'summarize', lambda text, model, prompt: '总结')
    result = process(client, integrations)
    assert result['status'] == 'complete' and result['transcript'] == '本地全文'
    assert len(paths) == 1 and not paths[0].exists()
    assert state.settings.get('asr')['backend'] == backend
    attempts = client.get(API).json()['attempts']
    assert [(a['stage'], a['model_id'], a['success'], a['fallback']) for a in attempts] == [
        ('summary', 'primary', 1, 0), ('asr', 'tiny', 1, 1), ('asr', model_id, 0, 0)]
    assert 'asr-secret' not in str(attempts)


def test_local_failure_cannot_recursively_fall_back(client):
    login(client)
    with client.app.state.store.connect() as db:
        db.execute("UPDATE videos SET transcript=''")
    assert client.put(API + '/whisper', json={'enabled': True, 'model': 'tiny'}).is_success

    class Local:
        @staticmethod
        def transcribe(url, settings):
            raise RuntimeError('raw-key')

    assert process(client, Local)['status'] == 'retry'
    attempts = client.get(API).json()['attempts']
    assert len(attempts) == 1 and not attempts[0]['fallback']
    assert attempts[0]['model_id'] == 'small' and 'raw-key' not in str(attempts)


def test_attempt_diagnostics_keep_only_safe_counts_and_reasons(client,monkeypatch):
    from app import integrations
    login(client)
    reasons = iter(['length','stop'])
    def reply(*a, **kw):
        return 200, {'choices':[{'message':{'content':'result','reasoning_content':'hidden-secret'},
                                 'finish_reason':next(reasons)}],
                     'usage':{'prompt_tokens':200,'completion_tokens':66,
                              'completion_tokens_details':{'reasoning_tokens':11}}}
    monkeypatch.setattr(integrations, '_json_request', reply)
    assert process(client, integrations)['status']=='complete'
    row, = client.get(API).json()['attempts']
    assert [r['reason'] for r in row['requests']]==['length','stop']
    assert row['requests'][0]==dict(reason='length',input=200,output=66,reasoning=11)
    assert 'secret' not in str(row)
    with client.app.state.store.connect() as db:
        db.execute("UPDATE videos SET status='pending'")
    monkeypatch.setattr(integrations, '_json_request', lambda *a,**kw: (200,{'choices':[{'finish_reason':'hidden-secret'}]}))
    assert process(client, integrations)['status']=='retry'
    row = client.get(API).json()['attempts'][0]
    assert row['requests'][0]['reason']=='other' and row['requests'][0]['input'] is None
    assert 'secret' not in str(row)
