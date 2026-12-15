import time
import pytest

from app.config import Settings
from app.db import Store
from app.worker import Worker


def test_pipeline_fail_retry_and_resume_without_retranscribing(tmp_path):
    store = Store(tmp_path/'pipeline.db')
    settings = Settings(store,'x'*40)
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,backfill,created_at) VALUES('作者','abc',1,1)")
        db.execute("INSERT INTO subscribers(email) VALUES('reader@example.com')")
        db.execute('INSERT INTO models(name,base_url,model_id,api_key,enabled) VALUES(?,?,?,?,1)', ('AI','https://ai.example','m',settings.encrypt('k')))
    class Controlled:
        transcripts = 0
        summaries = 0
        emails = []
        @staticmethod
        def fetch_posts(a, s):
            return [{'video_id':'1','author_name':'作者','published_at':100,'title':'标题','url':'https://www.douyin.com/video/1','media_url':'https://media.example/1'}]
        @classmethod
        def transcribe(cls, url, s):
            cls.transcripts += 1
            return '语音全文'
        @classmethod
        def summarize(cls, text, model, prompt):
            cls.summaries += 1
            if cls.summaries == 1:
                raise RuntimeError('never-store-the-api-key')
            return '总结内容'
        @classmethod
        def send_email(cls, email, record, s):
            cls.emails.append((email,record['summary'],record['transcript']))
    worker = Worker(store,settings,Controlled)
    assert worker.step('authors')
    assert worker.step('videos')
    row = store.one('SELECT * FROM videos')
    assert row['status'] == 'retry'
    assert 'never-store' not in row['error']
    assert row['transcript'] == '语音全文'
    with store.connect() as db:
        db.execute('UPDATE videos SET next_run=0')
    restarted = Worker(store,settings,Controlled)
    assert restarted.step('videos')
    assert Controlled.transcripts == 1
    assert restarted.step('deliveries')
    assert Controlled.emails == [('reader@example.com','总结内容','语音全文')]
    assert not restarted.step('deliveries')
    assert store.one('SELECT status FROM videos')['status'] == 'complete'


def test_disabled_subscriber_not_claimed_and_final_crash_visible(tmp_path):
    store = Store(tmp_path/'db')
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('a','a',1)")
        db.execute("INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,status,attempts,lease_until) VALUES('1',1,'a',1,'t','https://example.com','https://example.com','processing',5,1)")
    assert store.claim('videos','next',now=20) is None
    assert store.one('SELECT status FROM videos')['status'] == 'failed'


@pytest.mark.parametrize('asr_fails', [False, True])
def test_missing_track_retries_default_stream_in_same_task(tmp_path, monkeypatch, asr_fails):
    import wave
    from app import integrations as api
    store = Store(tmp_path/'media.db')
    settings = Settings(store, 's'*40)
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('作者','abc',1)")
        db.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url)
                      VALUES('723',1,'作者',1,'t','https://example.com','https://media.example/small')""")
        db.execute("INSERT INTO models(name,base_url,model_id,api_key,enabled) VALUES('M','https://example.com','m','',1)")
    streams = {'video': {'url':'https://media.example/main', 'size_bytes': 900},
               'streams':[{'url':'https://media.example/small', 'size_bytes':100}]}
    monkeypatch.setattr(api, '_dtk_fetch', lambda *a: ({'kind':'video','content_id':'723','media':streams}, None))
    urls = []
    def download(url, path, settings):
        urls.append(url)
        path.write_bytes(b'fixture')
    def ffmpeg(args, **kwargs):
        if len(urls)==2:
            with wave.open(args[-1], 'wb') as fp:
                fp.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
                fp.writeframes(b'\x01\x00' * 160)
        return api.subprocess.CompletedProcess(args, int(len(urls)==1))
    monkeypatch.setattr(api, '_download_media', download)
    monkeypatch.setattr(api.subprocess, 'run', ffmpeg)
    from types import SimpleNamespace
    def transcribe(*a, **kw):
        if asr_fails:
            raise api.IntegrationError('识别失败')
        return [SimpleNamespace(text='转写')], None
    whisper = SimpleNamespace(transcribe=transcribe)
    monkeypatch.setattr(api, '_whisper', lambda *a: whisper)
    monkeypatch.setattr(api, 'summarize', lambda *a: '完成')
    assert Worker(store, settings, api).step('videos')
    assert urls == ['https://media.example/small','https://media.example/main']
    if asr_fails:
        assert store.all("SELECT kind FROM activity WHERE kind LIKE '%_error'")==[{'kind':'asr_error'}]
        return
    assert store.one('SELECT status,attempts FROM videos') == {'status':'complete', 'attempts':1}
    assert store.one("SELECT count(*) n FROM model_attempts WHERE stage='asr'")['n'] == 1
    assert not store.all("SELECT * FROM activity WHERE kind LIKE '%_error'")


def test_worker_distinguishes_media_and_model_failures(tmp_path, monkeypatch):
    from app import integrations as api
    from app.alerts import problems
    from app.monitor import metrics
    store = Store(tmp_path/'stages.db')
    cfg = Settings(store, 's'*40)
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('作者','abc',1)")
        db.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url)
                      VALUES('723',1,'作者',1,'t','https://example.com','')""")
    worker = Worker(store, cfg, api)

    def fail(*args, **kwargs):
        raise api.IntegrationError('故障')
    for name, stage in [('refresh_media','collect'), ('_download_media','download'),
                        ('_extract_audio','extract'), ('transcribe','asr'), ('summarize','summary')]:
        with monkeypatch.context() as m:
            m.setattr(api,'refresh_media',lambda *a: 'https://example.com/a')
            m.setattr(api,'_download_media',lambda *a: None)
            m.setattr(api,'_extract_audio',lambda *a: None)
            m.setattr(api,'transcribe',lambda *a, **kw: '识别成功')
            m.setattr(api,name,fail)
            with store.connect() as db:
                db.execute("UPDATE videos SET attempts=0,next_run=0,status='pending',media_url='',transcript=''")
            assert worker.step('videos')
            assert store.one('SELECT kind FROM activity ORDER BY id DESC LIMIT 1')['kind']==stage+'_error'
    assert metrics(store, time.time())['asr_error']==1
    assert not problems(store, time.time())
    assert store.one('SELECT count(*) n FROM model_attempts')['n']==2
    assert store.one("SELECT count(*) n FROM activity WHERE kind='asr_ok'")['n']==1


def test_claim_hides_previous_failure_during_new_attempt(tmp_path):
    store = Store(tmp_path/'retry.db')
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('作者','abc',1)")
        db.execute("INSERT INTO subscribers(email) VALUES('test@example.com')")
        db.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,status,error)
                      VALUES('723',1,'作者',1,'t','https://example.com','', 'retry','过去的错误')""")
        db.execute("""INSERT INTO deliveries(video_id,subscriber_id,email,status,error)
                      VALUES(1,1,'test@example.com','retry','旧邮件错误')""")
    for table in ('videos','deliveries'):
        assert store.claim(table,'worker')['error']==''
        assert store.one(f'SELECT status,error FROM {table}')==dict(status='processing',error='')
