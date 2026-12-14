import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app.main import create_app
from app.worker import Worker


JOBS = '/api/admin/replays'
REQUEST = {'author_id': 1, 'start': '2024-01-01', 'end': '2024-01-02'}
START = 1704038400  # 上海时间 2024-01-01 00:00


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / 'test.db', 'x' * 40, 'strong-password', False)
    with app.state.store.connect() as db:
        db.execute("""INSERT INTO authors(name,source_id,created_at,initialized,baseline_at,last_polled)
                      VALUES('甲','first',1,1,1800000000,1810000000),('乙','second',2,0,0,NULL)""")
        db.execute("INSERT INTO subscribers(email,author_ids) VALUES('one@example.com','[1]'),('two@example.com','[2]')")
        db.execute("INSERT INTO models(name,base_url,model_id,enabled,api_key) VALUES('model','https://ai.example','m',1,?)",
                   (app.state.settings.encrypt('test'),))
    with TestClient(app) as c:
        yield c


def login(client):
    csrf = client.post('/api/login', json={'password': 'strong-password'}).json()['csrf']
    client.headers['X-CSRF-Token'] = csrf


class Source:
    @staticmethod
    def fetch_posts(author, settings):
        assert author['source_id'] == 'first'
        assert author['poll_cutoff'] == author['baseline_at'] == START
        return [dict(video_id=str(ts), title='标题', published_at=ts,
                     media_url='https://media.example/file', url='https://douyin.com/test')
                for ts in (START - 1, START, START + 172799, START + 172800)]

    @staticmethod
    def transcribe(url, cfg):
        return '原文'

    @staticmethod
    def summarize(transcript, model, prompt):
        return '摘要'

    @staticmethod
    def send_email(email, record, settings):
        assert email == 'one@example.com'
        assert record['id'] == 1


def run_scan(client, source=Source):
    state = client.app.state
    return Worker(state.store, state.settings, source).step('replays')


def test_request_requires_admin_and_valid_dates(client):
    assert client.get(JOBS).status_code == 401
    login(client)
    assert client.post(JOBS, json=REQUEST, headers={'X-CSRF-Token': 'wrong'}).status_code == 403
    assert client.post(JOBS, json={**REQUEST, 'start': '2024-02-01'}).status_code == 422
    assert client.post(JOBS, json={**REQUEST, 'author_id': 9}).status_code == 404
    assert not run_scan(client)


def test_admin_replay_defaults_and_resend_are_separate(client):
    login(client)
    page = BeautifulSoup(client.get('/admin').text, 'html.parser')
    form = page.select_one('#tasks #replay-form')
    assert form is not None
    assert not form.select_one('[name=notify]').has_attr('checked')
    assert [b['data-days'] for b in form.select('button[data-days]')] == ['1', '3', '7', '30']
    assert page.select_one('#tasks #resend-form input[name=video_id][required]')
    scripts = [s['src'].split('?')[0] for s in page.select('script[src]')]
    assert scripts.index('/static/admin.js') < scripts.index('/static/replay.js')


@pytest.mark.parametrize('notify', [False, True])
def test_range_dedup_and_delivery_policy(client, notify):
    login(client)
    state = client.app.state
    store = state.store
    before = store.all('SELECT * FROM authors')
    job = {**REQUEST, 'notify': True} if notify else REQUEST
    assert client.post(JOBS, json=job).is_success
    assert client.post(JOBS, json=job).status_code == 409
    assert run_scan(client)
    assert not run_scan(client)
    assert store.all('SELECT * FROM authors') == before
    assert store.all('SELECT published_at FROM videos ORDER BY published_at') == [
        {'published_at': START}, {'published_at': START + 172799}]
    assert client.post(JOBS, json={**REQUEST, 'notify': not notify}).is_success
    assert run_scan(client)
    worker = Worker(store, state.settings, Source)
    assert worker.step('videos') and worker.step('videos') and not worker.step('videos')
    latest, first = client.get(JOBS).json()
    assert first['added'] == first['completed'] == 2 and first['skipped'] == 0
    assert latest['skipped'] == 2 and latest['added'] == 0
    assert first['mail_total'] == (2 if notify else 0)
    assert store.all('SELECT email FROM deliveries') == ([{'email': 'one@example.com'}] * 2 if notify else [])
    assert '摘要' in client.get('/').text


def test_failed_collection_redacts_error(client):
    class Unavailable:
        @staticmethod
        def fetch_posts(author, settings):
            raise RuntimeError('signed-url-secret')

    login(client)
    assert client.post(JOBS, json=REQUEST).is_success
    assert run_scan(client, Unavailable)
    report = client.get(JOBS).json()[0]
    assert report['status'] == 'failed' and report['error']
    assert 'signed-url-secret' not in str(report)
    assert not client.app.state.store.all('SELECT * FROM videos')


def test_pending_dtk_job_resumes_after_delay(client):
    from app.integrations import DtkTaskPending

    class Pending:
        @staticmethod
        def fetch_posts(author, settings):
            assert settings['_store'] is client.app.state.store
            raise DtkTaskPending('DTK 等待超时')

    login(client)
    assert client.post(JOBS, json=REQUEST).is_success
    assert run_scan(client, Pending)
    assert client.get(JOBS).json()[0]['status'] == 'pending'
    assert not run_scan(client)
    with client.app.state.store.connect() as db:
        db.execute('UPDATE replay_jobs SET lease_until=0')
    assert run_scan(client)
    assert client.get(JOBS).json()[0]['added'] == 2


def test_resend_checks_scope_confirmation_and_pending_delivery(client):
    login(client)
    state = client.app.state
    assert client.post(JOBS, json=REQUEST).is_success and run_scan(client)
    worker = Worker(state.store, state.settings, Source)
    path = JOBS + '/resend'
    body = dict(video_id=1, subscriber_id=1, email='one@example.com', confirm=True)
    assert client.post(path, json=body).status_code == 409
    assert worker.step('videos')
    preview = client.get(JOBS + '/videos/1').json()
    assert preview == {'id': 1, 'author_id': 1, 'author_name': '甲', 'title': '标题', 'published_at': START}
    assert client.post(path, json={**body, 'confirm': False}).status_code == 422
    assert client.post(path, json={**body, 'email': 'other@example.com'}).status_code == 409
    assert client.post(path, json={**body, 'subscriber_id': 2, 'email': 'two@example.com'}).status_code == 409
    assert client.post(path, json=body).is_success
    assert client.post(path, json=body).status_code == 409
    assert worker.step('deliveries')
    assert state.store.one('SELECT status FROM deliveries')['status'] == 'sent'
    assert client.post(path, json=body).is_success
    assert state.store.all('SELECT email,status,attempts FROM deliveries') == [
        {'email': 'one@example.com', 'status': 'pending', 'attempts': 0}]
    with state.store.connect() as db:
        db.execute("UPDATE subscribers SET email='changed@example.com' WHERE id=1")
    assert worker.step('deliveries')
    assert state.store.one('SELECT status FROM deliveries')['status'] == 'cancelled'
