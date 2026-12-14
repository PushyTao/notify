from datetime import datetime
from zoneinfo import ZoneInfo

from fastapi.testclient import TestClient
import pytest

from app.main import create_app


def at(iso):
    return datetime.fromisoformat(iso).replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / 'notify.db', 's'*40, 'strong-password', False)
    with app.state.store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('a','author',1)")
    with TestClient(app) as c:
        yield c


def capture(store, instant, price, minute=None, **extra):
    observed = at(instant)
    payload = dict(status='ready', key='shanghai', name='上证指数', code='sh000001', source='腾讯财经',
                   trade_date=instant[:10], as_of=minute or instant[11:16], price=price, change_pct=1.2,
                   points=[{'time': '09:30', 'price': 50}])
    assert store.claim_market('test', observed, 60)
    assert store.finish_market('test', {'shanghai': payload, **extra}, now=observed, next_run=observed+1)


def publish(store, instant):
    with store.connect() as db:
        return db.execute("""INSERT INTO videos
            (video_id,author_id,author_name,published_at,title,url,media_url,status)
            VALUES(?,1,'a',?,'内容','https://example.com','m','complete') RETURNING id""",
                          (instant, at(instant))).fetchone()['id']


def test_publish_anchor_retention_and_comparable_closes(client):
    store = client.app.state.store
    capture(store, '2026-11-13T10:00:10', 99)
    capture(store, '2026-11-13T10:01:10', 100, total={
        'status':'ready', 'key':'total', 'trade_date':'2026-11-13', 'as_of':'10:01',
        'name':'沪深成交额','source':'腾讯财经','code':'sh000002+sz399107', 'amount_yi':567.89, 'delta_yi':-20.3})
    capture(store, '2026-11-13T10:02:10', 999)
    video = publish(store, '2026-11-13T10:01:40')
    assert f'/records/{video}#market-review' in client.get('/').text
    for n, price in enumerate([101, 110, 98, 999, 107]):
        capture(store, f'2026-11-{16+n}T15:01:00', price, '15:00')
    capture(store, '2026-12-10T10:00:00', 500)
    text = client.get(f'/records/{video}').text
    assert '发布时行情' in text and '100.00' in text
    assert '567.89' in text and '-20.30' in text
    assert '999.00' not in text and '500.00' not in text
    for value in ('+1.00%', '-2.00%', '+7.00%', '2026-11-16', '2026-11-18', '2026-11-20'):
        assert value in text
    history = store.all('SELECT * FROM market_history')
    assert len(history) == 7
    assert all('points' not in row['payload'] for row in history)


def test_missing_or_stale_snapshot_never_borrows_future_quotes(client):
    store = client.app.state.store
    capture(store, '2026-11-16T10:00:20', 900)
    capture(store, '2026-11-16T11:00:10', 910)
    for instant in ['2026-11-16T10:00:15', '2026-11-16T10:59:00']:
        video = publish(store, instant)
        text = client.get(f'/records/{video}').text
        assert '缺少发布前的有效行情快照' in text
        assert '900.00' not in text and '910.00' not in text
