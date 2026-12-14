import pytest
from bs4 import BeautifulSoup
from fastapi.testclient import TestClient

from app.main import create_app
from app.worker import Worker


API = '/api/admin/notifications'


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / 'db', 'x' * 40, 'strong-password', False)
    with app.state.store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('甲','a',1),('乙','b',1)")
        db.execute("INSERT INTO subscribers(email,author_ids) VALUES('a@example.com','[1]'),('b@example.com','[]')")
        db.execute("""INSERT INTO videos(video_id,author_id,author_name,title,transcript,published_at,url,media_url)
                      VALUES('1',1,'甲','Ai <script>x</script>','原文 强势',1700028000,'https://example.org','media')""")
        db.execute("""INSERT INTO models(name,base_url,model_id,enabled,api_key)
                      VALUES('AI','https://example.org','test',1,'')""")
    with TestClient(app) as c:
        yield c


def login(client):
    client.headers['X-CSRF-Token'] = client.post('/api/login', json={'password': 'strong-password'}).json()['csrf']


class Adapter:
    @staticmethod
    def summarize(text, model, prompt):
        return '**放量** [AI](https://example.org/AI) <img src=x>'

    @staticmethod
    def send_email(email, record, settings):
        raise AssertionError('收件人已更新订阅范围')


def worker(client, adapter=Adapter):
    state = client.app.state
    return Worker(state.store, state.settings, adapter)


def test_highlights_text_only_in_feed_and_detail(client):
    assert client.get(API).status_code == 401
    login(client)
    assert client.put(API, json={'keywords': ['AI', '放量', '强势', '<script>']}).is_success
    assert worker(client).step('videos')
    for path in ('/', '/records/1'):
        page = BeautifulSoup(client.get(path).text, 'html.parser')
        article = page.select_one('article.record')
        assert article.select_one('strong mark').text == '放量'
        assert article.select_one('a[href="https://example.org/AI"] mark').text == 'AI'
        assert article.select_one('.transcript mark').text == '强势'
        assert not article.select('script,img')
        assert '<script>' in article.text


def test_keyword_preferences_filter_before_queue_and_again_at_send(client):
    login(client)
    assert client.put(API + '/1', json={'keywords': ['无关']}).is_success
    assert client.put(API + '/2', json={'keywords': ['ai', '无关']}).is_success
    assert worker(client).step('videos')
    db = client.app.state.store
    assert db.all('SELECT email FROM deliveries') == [{'email': 'b@example.com'}]
    assert client.put(API + '/2', json={'keywords': ['无关']}).is_success
    assert worker(client).step('deliveries')
    assert db.one('SELECT status FROM deliveries')['status'] == 'cancelled'


@pytest.fixture
def outbox(client, monkeypatch):
    from app import integrations
    sent = []

    class SMTP:
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def send_message(self, message, **kwargs):
            sent.append(message)

    monkeypatch.setattr(integrations.smtplib, 'SMTP', SMTP)
    monkeypatch.setattr(Adapter, 'send_email', staticmethod(integrations.send_email))
    client.app.state.settings.save('smtp', {'host': 'smtp.example', 'tls': 'none', 'from_email': 'from@example.com'})
    return sent


def test_subject_template_summary_override_and_safe_highlighting(client, outbox):
    login(client)
    assert client.put(API, json={'subject': '注入\nBcc: a@a.com'}).status_code == 422
    assert client.put(API, json={'subject': '{author.__class__}'}).status_code == 422
    assert client.put(API, json={'site_url': 'javascript:bad'}).status_code == 422
    assert client.put(API, json={'keywords': ['AI', '放量'], 'subject': '{author} {date} {title}',
                                'site_url': 'https://notify.example/', 'content': 'summary'}).is_success
    assert client.put(API + '/1', json={'content': 'full'}).is_success
    task = worker(client)
    assert task.step('videos') and task.step('deliveries') and task.step('deliveries')
    assert len(outbox) == 2
    for message in outbox:
        assert '甲 2023-11-15 Ai' in str(message['Subject'])
        plain, html = [part.get_content() for part in message.iter_parts()]
        page = BeautifulSoup(html, 'html.parser')
        assert not page.select('script,img')
        assert page.select_one('strong mark').text == '放量'
        assert page.select_one('a[href="https://notify.example/records/1"]')
        assert 'https://notify.example/records/1' in plain
        for text in (page.text, plain):
            assert ('原文 强势' in text) == (str(message['To']) == 'a@example.com')


def daily_setup(client, monkeypatch):
    from app import notifications
    login(client)
    assert client.put(API + '/1', json={'mode': 'daily', 'at': '17:30'}).is_success
    db = client.app.state.store
    with db.connect() as conn:
        conn.execute("UPDATE subscribers SET enabled=0 WHERE id=2")
        conn.execute("""INSERT INTO videos(video_id,author_id,author_name,title,transcript,published_at,url,media_url)
                        VALUES('2',1,'甲','第二条','二',1700028001,'https://example.org/2','media'),
                              ('3',2,'乙','禁止跨订阅','三',1700028002,'https://example.org/3','media')""")
    monkeypatch.setattr(notifications, 'now', lambda: 1700028000)  # 2023-11-15 14:00:00 +08
    task = worker(client)
    assert all(task.step('videos') for _ in range(3))
    assert db.one("SELECT next_run FROM deliveries WHERE status='pending'")['next_run'] == 1700040600
    assert db.claim('deliveries', 'early', now=1700040599) is None
    return task, db


def test_daily_batches_only_due_subscribed_records(client, monkeypatch, outbox):
    task, db = daily_setup(client, monkeypatch)
    assert task.step('deliveries') and not task.step('deliveries')
    assert len(outbox) == 1 and str(outbox[0]['To']) == 'a@example.com'
    for part in outbox[0].iter_parts():
        assert '第二条' in part.get_content() and 'Ai' in part.get_content()
        assert '禁止跨订阅' not in part.get_content()
    assert db.all('SELECT status FROM deliveries') == [{'status': 'sent'}, {'status': 'sent'}]
    assert len(db.all("SELECT * FROM activity WHERE kind='sent'")) == 1


def test_daily_retry_rechecks_each_record_and_releases_group(client, monkeypatch, outbox):
    task, db = daily_setup(client, monkeypatch)
    assert worker(client, type('Broken', (), {'send_email': lambda *a: 1 / 0})).step('deliveries')
    assert not outbox and not task.step('deliveries')
    assert client.put(API + '/1', json={'mode': 'daily', 'keywords': ['第二条']}).is_success
    with db.connect() as conn:
        conn.execute("UPDATE deliveries SET next_run=0 WHERE status='retry'")
    assert task.step('deliveries') and len(outbox) == 1
    assert db.all('SELECT status FROM deliveries ORDER BY video_id') == [{'status': 'cancelled'}, {'status': 'sent'}]
    assert len(db.all("SELECT * FROM activity WHERE kind='sent'")) == 1
    for part in outbox[0].iter_parts():
        assert '第二条' in part.get_content() and 'Ai ' not in part.get_content()


def test_last_daily_attempt_crash_leaves_no_stranded_rows(client, monkeypatch):
    task, db = daily_setup(client, monkeypatch)
    with db.connect() as conn:
        conn.execute("UPDATE deliveries SET status='processing',attempts=5,lease_until=1 WHERE status='pending'")
    assert not task.step('deliveries')
    assert db.all('SELECT status FROM deliveries') == [{'status': 'failed'}, {'status': 'failed'}]
