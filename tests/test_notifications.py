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
