from datetime import datetime
import json
from app.monitor import ZONE,observe,write
from app.alerts import daily, Alerts
from app.db import Store
from app.config import Settings


def test_report_china_time_and_restart(tmp_path):
    db=Store(tmp_path/'report.db')
    settings=Settings(db,'s'*40)
    now=datetime(2026,12,14,17,0,tzinfo=ZONE).timestamp()
    (tmp_path/'backup-status.json').write_text(json.dumps({'last_success':now-90,'error':True}))
    data=observe(db,settings,now)
    assert data['values']['last_backup']==now-90 and 'backup' in data['issues']
    sent=[]
    sender=lambda *args: sent.append(args)
    daily(db,settings,data,now,sender)
    assert not sent
    write(db,'alerts',Alerts(email='ops@example.com',report=True,report_time='17:00').model_dump())
    daily(db,settings,data,now-5,sender)
    assert not sent
    daily(db,settings,data,now,sender)
    daily(Store(db.path),settings,data,now+120,sender)
    assert len(sent)==1 and '2026-12-14' in sent[0][1] and '备份' in sent[0][2]
