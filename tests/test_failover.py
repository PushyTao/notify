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
