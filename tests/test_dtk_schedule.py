import pytest

from app.config import Settings
from app.db import Store
from app.dtk_tasks import retry_delay
from app.service import Service


def test_failure_backoff_respects_queue_depth(tmp_path, monkeypatch):
    store = Store(tmp_path / 'notify.db')
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('test','u',1)")
        db.execute("INSERT INTO runtime(key,value) VALUES('dtk_queue_depth',20)")
        db.execute("INSERT INTO runtime(key,value) VALUES('monitor_heartbeat',90)")
    task = store.claim('authors', 'worker', now=100)
    monkeypatch.setattr('app.db.time.time', lambda: 100)
    store.fail('authors', task, 'DTK')
    assert store.one('SELECT next_run FROM authors')['next_run'] == 340


@pytest.mark.parametrize('provider,depth,age,delay', [
    ('self_hosted', 0, 0, 600),
    ('self_hosted', 5, 12, 1200),
    ('self_hosted', 1, 90, 1200),
    ('self_hosted', 20, 0, 2400),
    ('self_hosted', 1, 300, 2400),
    ('generic', 20, 300, 600),
])
def test_dtk_backlog_only_slows_next_automatic_check(tmp_path, provider, depth, age, delay, monkeypatch):
    monkeypatch.setattr('app.dtk_tasks.time.time', lambda: 10)
    store = Store(tmp_path / 'notify.db')
    service = Service(store, Settings(store, 'a' * 40))
    with store.connect() as db:
        db.executemany('INSERT INTO runtime(key,value) VALUES(?,?)',
                       [('dtk_queue_depth', depth), ('dtk_queue_age', age), ('monitor_heartbeat',8)])
        db.execute("INSERT INTO authors(name,source_id,provider,created_at) VALUES('test','u',?,1)", (provider,))
    # 初次检查和管理员立即检查均可直接领取。
    service.poll_author(store.claim('authors', 'worker', now=10), lambda *_: [], now=10)
    author = store.one('SELECT * FROM authors')
    assert author['next_run'] == 10 + delay
    assert author['interval_seconds'] == 600
    with store.connect() as db:
        assert retry_delay(db, author, 60) == delay / 10
        assert retry_delay(db, author, 3600) == 3600
        db.execute('DELETE FROM runtime')
        db.execute('UPDATE authors SET next_run=0')
    service.poll_author(store.claim('authors', 'worker', now=20), lambda *_: [], now=20)
    assert store.one('SELECT next_run FROM authors')['next_run'] == 620


def test_stale_snapshot_does_not_slow_collection(tmp_path,monkeypatch):
    monkeypatch.setattr('app.dtk_tasks.time.time',lambda: 400)
    with Store(tmp_path/'queue.db').connect() as db:
        db.executemany("INSERT INTO runtime VALUES (?,?)",[('dtk_queue_depth',200),('monitor_heartbeat',100)])
        assert retry_delay(db,{'provider':'self_hosted'},60)==60
