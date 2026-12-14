from datetime import datetime
from app.monitor import write,read,ZONE
from app.digest import publish,Digest
from app.config import Settings
from app.db import Store

def test_digest_window_scope_and_retry(tmp_path):
    now=datetime(2026,12,14,17,5,tzinfo=ZONE).timestamp()
    db=Store(tmp_path/'test.db')
    cfg=Settings(db,'x'*40)
    with db.connect() as sql:
        sql.execute("INSERT INTO models(name,base_url,model_id,api_key,enabled) VALUES('x','https://example.org','test','',1)")
        sql.execute("INSERT INTO authors(name,source_id,created_at) VALUES('甲','dy',1)")
        for label,offset in [('今天',-400),('昨日',-86400),('未来',100)]:
            sql.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url,
                    transcript,summary,status) VALUES(?,1,'甲',?,?,?,'','全文','摘要','complete')""",
                    (label,now+offset,label,'https://example.org/'+label))
    calls=[]
    sent=[]
    def complete(model,prompt,text,limit):
        calls.append(text)
        return '观点综述'
    def send(*args):
        sent.append(args)
    publish(db,cfg,now,complete,send)
    write(db,'digest',Digest(enabled=True,email='ops@example.com',at='17:05').model_dump())
    publish(db,cfg,now-60,complete,send)
    assert not calls
    publish(db,cfg,now,complete,lambda *_:1/0)
    assert read(db,'digest_status')['error']
    publish(db,cfg,now+600,complete,send)
    publish(db,cfg,now+1800,complete,send)
    assert len(sent)==len(calls)==1
    assert '昨日' not in calls[0] and '未来' not in calls[0] and '今天' in calls[0]
    assert '观点综述' in sent[0][2] and 'https://example.org/今天' in sent[0][2]
