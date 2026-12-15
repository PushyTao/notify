from app.alerts import Alerts, dispatch, problems
from app.db import Store
from app.config import Settings
from app.monitor import write,read


def test_disabled_alerts_cannot_hold_monitor_unhealthy(tmp_path):
    from app.monitor import status
    store = Store(tmp_path/'m.db')
    write(store,'snapshot',{'at':100})
    write(store,'alert_failure',90)
    write(store,'report_failure',90)
    write(store,'alerts',Alerts().model_dump())
    assert status(store,110)['ok']


def test_alerts_coalesce_and_recover_across_restart(tmp_path):
    store=Store(tmp_path/'m.db')
    cfg=Settings(store,'k'*40)
    write(store,'alerts',Alerts(email='ops@example.com',enabled=True).model_dump())
    messages=[]
    def notify(*args):
        messages.append(args)
    dispatch(store,cfg,{'dtk':'故障','redis':'故障'},100,notify)
    dispatch(Store(store.path),cfg,{'dtk':'故障','redis':'暂时失败'},160,notify)
    assert len(messages)==1
    assert '故障' in messages[0][2]
    dispatch(store,cfg,{},220,notify)
    assert len(messages)==2 and '恢复' in messages[1][1]
    dispatch(store,cfg,{},280,notify)
    assert len(messages)==2


def test_failed_mail_not_marked_sent(tmp_path):
    store=Store(tmp_path/'m.db')
    cfg=Settings(store,'k'*40)
    write(store,'alerts',Alerts(email='ops@example.com',enabled=True).model_dump())
    def offline(*args):
        raise OSError('secret')
    dispatch(store,cfg,{'worker':'无心跳'},100,offline)
    assert read(store,'alert_failure')
    sent=[]
    dispatch(store,cfg,{'worker':'无心跳'},500,lambda *args:sent.append(args))
    assert len(sent)==1 and not read(store,'alert_failure')


def test_failure_streak_clears_on_success(tmp_path):
    store=Store(tmp_path/'m.db')
    with store.connect() as db:
        db.executemany("INSERT INTO activity(kind,ref,at) VALUES(?,1,100)", [('asr_error',)]*3+[('mail_error',)]*3)
    assert set(problems(store,110))=={'asr','mail'}
    with store.connect() as db:
        db.execute("INSERT INTO activity(kind,ref,at) VALUES('asr_ok',1,120)")
    assert set(problems(store,130))=={'mail'}


def test_summary_success_from_cached_text_does_not_clear_failed_asr(tmp_path):
    store=Store(tmp_path/'stages.db')
    with store.connect() as db:
        for stage in ('download','extract','collect','asr','summary'):
            db.executemany('INSERT INTO activity(kind,ref,at) VALUES(?,1,100)', [(stage+'_error',)]*3)
        db.execute("INSERT INTO activity(kind,ref,at) VALUES('completed',2,110)")
    assert set(problems(store,120)) == {'collect','download','extract','asr'}
    with store.connect() as db:
        db.execute("INSERT INTO activity(kind,ref,at) VALUES('asr_ok',2,125)")
    assert set(problems(store,130)) == {'collect','download','extract'}
