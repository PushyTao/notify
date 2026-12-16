import pytest
from fastapi.testclient import TestClient

from app.main import create_app


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(db_path=tmp_path/'web.db', secret_key='s'*40, admin_password='strong-password-123'))


def login(client):
    response = client.post('/api/login', json={'password':'strong-password-123'})
    assert response.status_code == 200
    return {'X-CSRF-Token': response.json()['csrf']}


def test_task_filters_cover_history_and_follow_retries(client):
    url = '/api/admin/tasks/videos'
    assert client.get(url).status_code == 401
    headers = login(client)
    with client.app.state.store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('甲','a',1)")
        db.execute("INSERT INTO subscribers(email) VALUES('one@example.com')")
        db.executemany("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,status)
                          VALUES(?,1,'甲',100,'标题','','private',?)""",
                       [(str(i), 'failed' if i <= 21 else 'complete') for i in range(1, 223)])
        db.executemany("""INSERT INTO deliveries(video_id,subscriber_id,email,status)
                          VALUES(?,1,'one@example.com',?)""",
                       [(i, s) for i, s in enumerate(['failed', 'retry', 'grouped'] + ['sent'] * 201, 1)])

    assert 'videos' not in client.get('/api/admin/state?include_tasks=false').json()
    assert client.get(url).json()['items'][0]['id'] == 222
    failed = client.get(url + '?status=failed').json()
    assert failed['counts']['failed'] == 21 and failed['counts']['all'] == 222
    assert [v['id'] for v in failed['items']] == list(range(21, 1, -1))
    assert 'media_url' not in failed['items'][0]
    last = client.get(url + '?status=failed&page=2').json()
    assert last['pages'] == 2 and [v['id'] for v in last['items']] == [1]
    assert client.post('/api/admin/videos/1/retry', headers=headers).is_success
    updated = client.get(url + '?status=failed&page=2').json()
    assert updated['page'] == 1 and updated['counts']['failed'] == 20
    assert updated['counts']['pending'] == 1

    mail = '/api/admin/tasks/deliveries'
    result = client.get(mail + '?status=failed').json()
    assert [row['id'] for row in result['items']] == [1]
    assert result['counts']['grouped'] == result['counts']['retry'] == 1
    assert result['counts']['sent'] == 201
    assert client.post('/api/admin/deliveries/1/retry', headers=headers).is_success
    assert client.get(mail + '?status=failed').json()['items'] == []
    for path in [url + '?page=0', url + '?status=sent', mail + '?status=complete', '/api/admin/tasks/auth']:
        assert client.get(path).status_code == 422


def test_manual_retry_refreshes_old_signed_url_before_first_download(client):
    headers = login(client)
    store = client.app.state.store
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('甲','a',1)")
        db.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,status,attempts)
                      VALUES('1',1,'甲',100,'视频','https://example.com/1','https://cdn.example/old','failed',5)""")
    assert client.post('/api/admin/videos/1/retry', headers=headers).is_success
    task = store.claim('videos', 'worker')
    assert task['attempts'] == 1 and not task['media_url']


def test_remove_tracked_author_keeps_history_and_allows_adding_again(client):
    h = login(client)
    url = '/api/admin/authors'
    author = {'name': '甲', 'source_id': 'abc'}
    assert client.post(url, headers=h, json=author).is_success
    db = client.app.state.store
    with db.connect() as conn:
        conn.execute("INSERT INTO subscribers(email) VALUES('one@example.com')")
        conn.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,transcript,summary,status)
                        VALUES('one',1,'甲',100,'标题','https://example.com/1','','正文','摘要','complete'),
                              ('two',1,'甲',101,'待处理','https://example.com/2','','','','pending')""")
        conn.execute("INSERT INTO deliveries(video_id,subscriber_id,email,status) VALUES(1,1,'one@example.com','sent')")
    assert client.delete(url+'/1', headers=h).is_success
    state = client.get('/api/admin/state').json()
    assert state['authors'] == [] and state['status']['counts']['authors'] == 0
    assert '正文' in client.get('/records/1').text
    assert state['deliveries'][0]['status'] == 'sent'
    assert db.claim('authors','test') is None and db.claim('videos','test') is None
    assert client.put(url+'/1', headers=h, json=author).status_code == 404
    assert client.post(url+'/1/poll', headers=h).status_code == 404
    assert client.post('/api/admin/subscribers',headers=h,json={'email':'other@example.com','author_ids':[1]}).status_code == 422
    assert client.post(url, headers=h, json=author).json()['id'] == 1
    assert db.claim('authors','test')['source_id'] == 'abc'
    assert db.claim('videos','test') is None
    assert client.post(url, headers=h, json=author).status_code == 409
    assert db.all('PRAGMA foreign_key_check') == []


def test_removing_author_stops_pending_mail_and_blocks_retries(client):
    h = login(client)
    db = client.app.state.store
    with db.connect() as conn:
        conn.execute("INSERT INTO authors(name,source_id,created_at) VALUES('甲','a',1)")
        conn.execute("INSERT INTO subscribers(email) VALUES('one@example.com')")
        conn.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,status)
                        VALUES('one',1,'甲',100,'标题','https://example.com/1','','complete'),
                              ('two',1,'甲',101,'失败','https://example.com/2','','failed')""")
        conn.execute("INSERT INTO deliveries(video_id,subscriber_id,email) VALUES(1,1,'one@example.com')")
    assert client.delete('/api/admin/authors/1', headers=h).is_success
    assert db.claim('deliveries','test') is None
    assert client.post('/api/admin/videos/2/retry', headers=h).status_code == 409
    assert db.one('SELECT status FROM videos WHERE id=2')['status'] == 'failed'
    body = {'video_id':1,'subscriber_id':1,'email':'one@example.com','confirm':True}
    assert client.post('/api/admin/replays/resend',headers=h,json=body).status_code == 409


def test_delete_unreferenced_author_and_protect_explicit_scope(client):
    h = login(client)
    for source in ['a','b']:
        client.post('/api/admin/authors', headers=h, json={'name':source,'source_id':source})
    client.post('/api/admin/subscribers',headers=h,json={'email':'one@example.com','author_ids':[1]})
    assert client.delete('/api/admin/authors/2',headers=h).is_success
    assert client.delete('/api/admin/authors/1',headers=h).status_code == 409
    state = client.get('/api/admin/state').json()
    assert state['subscribers'][0]['author_ids'] == [1]
    assert [a['id'] for a in state['authors']] == [1]


@pytest.mark.parametrize('removed',[1,2])
def test_remove_author_does_not_cancel_other_authors_daily_mail(client,removed):
    from app.service import Service
    h = login(client)
    store = client.app.state.store
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('甲','a',1),('乙','b',1)")
        db.execute("INSERT INTO subscribers(email) VALUES('one@example.com')")
        db.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,status)
                      VALUES('1',1,'甲',101,'标题','https://example.com/1','','complete'),
                            ('2',2,'乙',102,'标题','https://example.com/2','','complete')""")
        db.execute("""INSERT INTO deliveries(video_id,subscriber_id,email,status,next_run)
                      VALUES(1,1,'one@example.com','pending',120),(2,1,'one@example.com','grouped',120)""")
        db.execute("""INSERT INTO daily_mail VALUES(1,1,120,'one@example.com'),(2,1,120,'one@example.com')""")
    assert client.delete(f'/api/admin/authors/{removed}',headers=h).is_success
    assert store.claim('deliveries','test',now=119) is None
    mail = store.claim('deliveries','test',now=120)
    sent = []
    Service(store,client.app.state.settings).deliver(mail,lambda _,body,cfg:sent.append(body))
    assert [v['author_id'] for v in sent[0]['entries']] == [3-removed]
    assert store.one('SELECT status FROM deliveries WHERE video_id=?',(removed,))['status']=='cancelled'
    assert not store.all('SELECT * FROM daily_mail')


def test_auth_csrf_and_secret_redaction(client):
    assert client.get('/api/admin/state').status_code == 401
    headers = login(client)
    assert client.post('/api/admin/models', json={'name':'X','base_url':'https://example.com','model_id':'x','api_key':'secret'}).status_code == 403
    result = client.post('/api/admin/models', headers=headers, json={'name':'X','base_url':'https://example.com','model_id':'x','api_key':'super-secret','enabled':True})
    assert result.status_code == 200
    state = client.get('/api/admin/state').json()
    assert state['models'][0]['api_key_set'] is True
    assert 'super-secret' not in str(state)
    assert client.post('/api/logout', headers=headers).status_code == 200
    assert client.get('/api/admin/state').status_code == 401


def test_multiple_models_exactly_one_active(client):
    h = login(client)
    for n in range(2):
        assert client.post('/api/admin/models', headers=h, json={'name':str(n),'base_url':'https://example.com/v1','model_id':'m','enabled':True}).status_code == 200
    models = client.get('/api/admin/state').json()['models']
    assert sum(x['enabled'] for x in models) == 1
    assert models[-1]['enabled'] == 1


def test_mimo_settings_keep_secrets_private_and_allow_switch_back(client):
    h = login(client)
    from bs4 import BeautifulSoup
    page = BeautifulSoup(client.get('/admin').text, 'html.parser')
    form = page.select_one('#asr-form')
    assert {option['value'] for option in form.select('select[name="backend"] option')} == {'local', 'api', 'mimo'}
    assert form.select_one('#asr-hint') is not None
    scripts = [s['src'].split('?')[0] for s in page.select('script[src]')]
    assert scripts.index('/static/asr.js') < scripts.index('/static/admin.js')
    url = '/api/admin/settings/asr'
    cfg = {'backend': 'mimo', 'model': 'mimo-v2.5-asr', 'base_url': 'https://api.xiaomimimo.com/v1',
           'language': 'zh', 'api_key': 'mimo-secret'}
    assert client.put(url, headers=h, json=cfg).status_code == 200
    assert client.put(url, headers=h, json={'api_key': '', 'language': 'auto'}).status_code == 200
    state = client.get('/api/admin/state').json()['settings']['asr']
    assert state['backend'] == 'mimo' and state['api_key_set'] is True
    assert 'mimo-secret' not in str(state)
    for values in [{'language': 'ja'}, {'model': 'small'}]:
        assert client.put(url, headers=h, json=values).status_code == 422
    assert client.put(url, headers=h, json={'backend': 'local', 'model': 'small'}).status_code == 200
    state = client.get('/api/admin/state').json()['settings']['asr']
    assert state['backend'] == 'local' and state['api_key_set'] is False
    # A different provider must not inherit the old provider's credential.
    assert client.put(url, headers=h, json={**cfg, 'api_key': ''}).status_code == 422


def test_author_and_subscriber_validation(client):
    h = login(client)
    r = client.post('/api/admin/authors', headers=h, json={'name':'作者','source_id':'https://www.douyin.com/user/abc','interval_seconds':600})
    assert r.status_code == 200
    a = client.get('/api/admin/state').json()['authors'][0]
    assert a['source_id'] == 'abc'
    assert client.post('/api/admin/subscribers', headers=h, json={'email':'bad'}).status_code == 422
    assert client.post('/api/admin/subscribers', headers=h, json={'email':'a@example.com','author_ids':[999]}).status_code == 422
    assert client.post('/api/admin/subscribers', headers=h, json={'email':'a@example.com','author_ids':[a['id']]}).status_code == 200
    assert client.put('/api/admin/settings/smtp', headers=h, json={'port':-1}).status_code == 422
    assert client.put('/api/admin/settings/collector', headers=h, json={'base_url':'file:///etc/passwd'}).status_code == 422


def test_login_throttles_and_password_change_revokes_all_sessions(client):
    h = login(client)
    r = client.post('/api/admin/password', headers=h, json={'current_password':'strong-password-123','new_password':'changed-password-123'})
    assert r.status_code == 200
    assert client.get('/api/admin/state').status_code == 401
    for _ in range(5):
        client.post('/api/login', json={'password':'wrong'})
    assert client.post('/api/login', json={'password':'wrong'}).status_code == 429


def test_public_order_sort_and_no_admin_link(client):
    store = client.app.state.store
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('作者','abc',1)")
        for vid, published in [('old',100),('new',200)]:
            db.execute("INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,transcript,summary,status) VALUES(?,1,'作者',?,?,'https://www.douyin.com/video/1','https://example.com/v','全文','摘要','complete')", (vid,published,vid))
    response = client.get('/')
    assert response.status_code == 200
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(response.text, 'html.parser')
    assert not soup.select('a[href="/admin"]')
    assert response.text.index('new') < response.text.index('old')
    text = soup.get_text()
    labels = ['更新时间','博主名称','总结内容','内容全文','原视频标题','原视频链接']
    positions = [text.index(label) for label in labels]
    assert positions == sorted(positions)


def test_public_summary_markdown_is_rendered_by_routes(client):
    from bs4 import BeautifulSoup
    with client.app.state.store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('Author','abc',1)")
        cursor = db.execute(
            "INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,transcript,summary,status) "
            "VALUES('markdown',1,'Author',100,'Title','https://www.douyin.com/video/1','https://example.com/v',?,?,'complete')",
            ('**原始全文**', '## 总结\n\n**重点**\n\n<script>alert(1)</script>'),
        )
        record_id = cursor.lastrowid
    for url in ['/', f'/records/{record_id}']:
        response = client.get(url)
        assert response.status_code == 200
        page = BeautifulSoup(response.text, 'html.parser')
        summary = page.select_one('.record-field.summary dd')
        assert summary.select_one('h2').text == '总结'
        assert summary.select_one('strong').text == '重点'
        assert summary.select_one('script') is None
        transcript = page.select_one('.transcript .prose')
        assert transcript.text == '**原始全文**'
        assert transcript.select_one('strong') is None


def test_finance_home_has_fixed_market_cards_and_independent_total(client):
    from bs4 import BeautifulSoup
    page = BeautifulSoup(client.get('/').text, 'html.parser')
    assert '长虹' in page.title.text
    panel = page.select_one('[data-market-panel]')
    assert panel is not None
    assert [card.select_one('h3').text for card in panel.select('[data-market-item]')] == [
        '上证指数', '深成指', '创业板指', '科创综指', '科创50',
        '沪深300', '中证1000', '证券板块', '银行板块', '半导体板块',
    ]
    total = panel.select_one('[data-market-total]')
    assert '沪深成交额' in total.get_text()
    assert total.find_parent('details') is None
    assert '等待行情更新' in panel.get_text()
    assert '暂无可比数据' in panel.get_text()
    assert not page.select('a[href="/admin"]')
    assert page.select_one('script[src^="/static/market.js?v="][defer]')
    assert page.select_one('script[src^="/static/market-strip.js?v="][defer]')
    assert page.select_one('main').find(recursive=False) == panel
    assert panel.select_one('[data-market-rail]')['tabindex'] == '0'
    assert len(panel.select('dialog')) == 11
    assert len(panel.select('[data-market-drag]')) == 10
    assert not total.select('[data-market-drag]')


def test_static_assets_use_content_versions_to_avoid_mixed_deployments(client):
    import hashlib
    from pathlib import Path
    from urllib.parse import urlsplit, parse_qs
    from bs4 import BeautifulSoup
    page = BeautifulSoup(client.get('/').text, 'html.parser')
    urls = [node.get('src') or node.get('href') for node in page.select('script[src], link[rel=stylesheet]')]
    for url in urls:
        parts = urlsplit(url)
        path = Path(__file__).parents[1] / 'app' / parts.path.lstrip('/')
        assert parse_qs(parts.query).get('v') == [hashlib.sha256(path.read_bytes()).hexdigest()[:12]]


def test_chunked_body_limit_without_content_length(client):
    chunks = (part for part in [b'{"password":"', b'x'*70000, b'"}'])
    response = client.post('/api/login', content=chunks, headers={'Content-Type':'application/json'})
    assert response.status_code == 413
    small = (part for part in [b'{"password":', b'"strong-password-123"}'])
    assert client.post('/api/login', content=small, headers={'Content-Type':'application/json'}).status_code == 200


def test_summary_budget_for_saved_model(client):
    h = login(client)
    url = '/api/admin/models'
    body = dict(name='MiMo', model_id='mimo-v2.6-flash', base_url='https://api.example')
    assert client.post(url, headers=h, json=body).is_success
    model, = client.get('/api/admin/state').json()['models']
    assert model['max_output_tokens'] == 4096
    assert client.put(url+'/1', headers=h, json=dict(body, max_output_tokens=8192)).is_success
    assert client.get('/api/admin/state').json()['models'][0]['max_output_tokens'] == 8192
    assert client.put(url+'/1', headers=h, json=dict(body, max_output_tokens=-1)).status_code == 422


def test_edit_mimo_thinking(client):
    headers = login(client)
    url = '/api/admin/models'
    body = dict(name='MiMo', model_id='mimo-v2.6-flash', base_url='https://api.example', api_key='private')
    assert client.post(url, headers=headers, json=body).is_success
    assert not client.get('/api/admin/state').json()['models'][0]['thinking']
    assert client.put(url+'/1', headers=headers, json=dict(body, api_key='', thinking=True)).is_success
    saved = client.get('/api/admin/state').json()['models'][0]
    assert saved['thinking'] and saved['api_key_set'] and 'private' not in str(saved)
