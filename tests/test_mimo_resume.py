import pytest
import wave

from app import integrations as api
from app.config import Settings
from app.db import Store
from app.worker import Worker


def fixture(tmp_path, monkeypatch):
    store = Store(tmp_path / 'resume.db')
    settings = Settings(store, 's'*40)
    settings.save('asr', {'backend':'mimo','model':'mimo-v2.5-asr','api_key':'private'})
    with store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('作者','abc',1)")
        db.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url)
                      VALUES('723',1,'作者',1,'t','https://example.com','https://media.example/a')""")
        db.execute("INSERT INTO models(name,base_url,model_id,api_key,enabled) VALUES('M','https://example.com','m','',1)")
    pcm = [1, 2, 3]
    def extract(media, wav, settings):
        with wave.open(str(wav),'wb') as fp:
            fp.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
            for value in pcm:
                fp.writeframes(bytes([value, 0])*16000)
    calls = []
    def reply(*args, **kw):
        calls.append(len(calls)+1)
        reason = 'length' if len(calls)==2 else 'stop'
        return 200, {'choices':[{'finish_reason':reason, 'message':{'content':'text-'+str(len(calls))}}],
                     'usage': {'prompt_tokens':4, 'completion_tokens':5}}
    monkeypatch.setattr(api, 'MIMO_SEGMENT_SECONDS', 1)
    monkeypatch.setattr(api, 'refresh_media', lambda *a:'https://media.example/new')
    monkeypatch.setattr(api, '_download_media', lambda *a: None)
    monkeypatch.setattr(api, '_extract_audio', extract)
    monkeypatch.setattr(api, '_json_request', reply)
    monkeypatch.setattr(api, 'summarize', lambda *a: '摘要')
    assert Worker(store, settings, api).step('videos')
    assert store.one('SELECT status,transcript FROM videos')==dict(status='retry',transcript='')
    assert not store.all('SELECT * FROM deliveries')
    assert calls==[1,2]
    with store.connect() as db:
        db.execute('UPDATE videos SET next_run=0')
    return store,settings,pcm,calls


@pytest.mark.parametrize('change', ['none','audio','language','endpoint'])
def test_restart_reuses_only_verified_audio_and_matching_asr(tmp_path, monkeypatch, change):
    store,settings,pcm,calls = fixture(tmp_path,monkeypatch)
    if change=='audio':
        pcm[0] = 8
    if change=='language':
        settings.save('asr', {'language':'en'})
    if change=='endpoint':
        settings.save('asr', {'base_url':'https://different.example/v1'})
    restarted = Store(store.path)
    assert Worker(restarted, Settings(restarted,'s'*40), api).step('videos')
    expected = ['text-1','text-3','text-4'] if change=='none' else ['text-3','text-4','text-5']
    assert store.one('SELECT transcript FROM videos')['transcript'].splitlines()==expected
    assert len(calls)==(4 if change=='none' else 5)
    assert store.one("SELECT sum(calls) n FROM usage_day WHERE stage='asr'")['n']==len(calls)
    assert not store.all('SELECT * FROM mimo_segments')


def test_cancel_discards_private_partial_text(tmp_path, monkeypatch):
    store,settings,_,_ = fixture(tmp_path,monkeypatch)
    row, = store.all('SELECT * FROM mimo_segments')
    assert 'text-1' not in str(row) and 'private' not in str(row)
    assert settings.decrypt(row['content'])=='text-1'
    with store.connect() as db:
        db.execute("UPDATE videos SET status='cancelled'")
    assert not store.all('SELECT * FROM mimo_segments')
