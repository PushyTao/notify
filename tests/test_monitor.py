from app.db import Store
from app.config import Settings
from app.monitor import observe, status, metrics


def test_monitor_detects_stalls_without_confusing_quiet_authors(tmp_path,monkeypatch):
    from types import SimpleNamespace
    monkeypatch.setattr('app.monitor.shutil.disk_usage',lambda _:SimpleNamespace(used=36,total=100))
    store = Store(tmp_path/'m.db')
    cfg = Settings(store, 'x'*40)
    assert status(store, 1000)['ok'] is False
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at,last_polled) VALUES('a','a',1,900)")
        db.execute("INSERT INTO runtime VALUES('worker_heartbeat',999)")
    result = observe(store,cfg,1000,probes=lambda *_: {'dtk':True,'queue':0,'queued':163,'oldest':650})
    assert 'queue' in result['issues'] and 'worker' not in result['issues']
    assert store.one("SELECT value FROM runtime WHERE key='dtk_queue_depth'")['value']==163
    assert not status(store,1001)['ok']
    assert not observe(store,cfg,1010,probes=lambda *_: {'dtk':True})['issues']
    assert status(store,1011)['ok']
    assert not status(store,1200)['ok']
    result = observe(store,cfg,3000,probes=lambda *_: {'dtk':False})
    assert {'worker','dtk','authors'} <= result['issues'].keys()


def test_metrics_are_based_on_processing_time(tmp_path):
    store=Store(tmp_path/'daily.db')
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('a','a',1)")
        db.execute("INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url) VALUES('1',1,'a',100,'t','u','m')")
        db.execute("UPDATE videos SET status='complete'")
    import time
    assert metrics(store,time.time())['completed']==1


def test_disk_alarm(tmp_path,monkeypatch):
    from types import SimpleNamespace
    db=Store(tmp_path/'test.db')
    monkeypatch.setattr('app.monitor.shutil.disk_usage',lambda _:SimpleNamespace(used=86,total=100))
    data = observe(db,Settings(db,'x'*40),500,lambda *_:{'redis_memory':89.5})
    assert {'disk','redis_memory'} <= data['issues'].keys()
