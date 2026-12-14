import json
import pytest
from app.config import Settings
from app.db import Store
from app.monitor import write
from app.research import analyze, history, init_db

NOW=1797225000
DATA={'sector':'银行','stance':'偏多','viewpoint':'关注银行成交','conditions':'持续放量','evidence':'银行放量'}

@pytest.fixture
def sample(tmp_path):
    db=Store(tmp_path/'test.db')
    with db.connect() as conn:
        init_db(conn)
        conn.execute("INSERT INTO authors(name,source_id,created_at) VALUES('甲','dy',1)")
        conn.execute("INSERT INTO models(name,base_url,model_id,api_key,enabled) VALUES('x','https://example.org','test','',1)")
        for i in range(3):
            conn.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,
                            transcript,summary,status) VALUES(?,1,'甲',?,'题','https://v.example/','','银行放量了','看银行','complete')""",
                         (str(i),NOW-i*100))
    return db,Settings(db,'x'*40)


def test_requires_opt_in_and_original_evidence(sample):
    db,settings=sample
    assert not analyze(db,settings,NOW,lambda *_:pytest.fail())
    write(db,'research',{'enabled':True})
    analyze(db,settings,NOW,lambda *_: json.dumps(dict(DATA,evidence='伪造引文')))
    assert not history(db)
    analyze(db,settings,NOW,lambda *_: json.dumps(DATA))
    assert history(db)[0]['video_id']==2
    analyze(db,settings,NOW+1000,lambda *_: json.dumps(dict(DATA,stance='中性')))
    assert history(db,1,'银行')[0]['previous']=='偏多'
    assert not history(db,1,'证券')


def test_research_web_and_admin(sample):
    from fastapi.testclient import TestClient
    from app.main import create_app
    db,settings=sample
    write(db,'research',{'enabled':True})
    analyze(db,settings,NOW,lambda *_: json.dumps(DATA))
    with TestClient(create_app(db.path,'x'*40,'testing-2026')) as client:
        assert client.get('/api/admin/research').status_code==401
        assert '银行放量' in client.get('/insights').text
