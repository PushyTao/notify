"""Independent checks. Never expose upstream response bodies or credentials."""
import argparse
import json
import logging
import os
import shutil
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from app.config import Settings, environment

ZONE = ZoneInfo('Asia/Shanghai')
SCHEMA = """
CREATE TABLE IF NOT EXISTS monitor_state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS activity (
 id INTEGER PRIMARY KEY, kind TEXT NOT NULL, ref INTEGER NOT NULL, at REAL DEFAULT (unixepoch())
);
CREATE INDEX IF NOT EXISTS activity_time ON activity(at);
CREATE TRIGGER IF NOT EXISTS activity_new AFTER INSERT ON videos BEGIN
 INSERT INTO activity(kind,ref) VALUES ('found',NEW.id);
END;
DROP TRIGGER IF EXISTS activity_video;
CREATE TRIGGER IF NOT EXISTS activity_completed AFTER UPDATE OF status ON videos
 WHEN NEW.status != OLD.status AND NEW.status='complete' BEGIN
 INSERT INTO activity(kind,ref) VALUES ('completed',NEW.id);
END;
CREATE TRIGGER IF NOT EXISTS activity_transcribed AFTER UPDATE OF transcript ON videos
 WHEN OLD.transcript='' AND NEW.transcript!='' BEGIN
 INSERT INTO activity(kind,ref) VALUES ('asr_ok',NEW.id);
END;
DROP TRIGGER IF EXISTS activity_mail;
CREATE TRIGGER IF NOT EXISTS activity_mail_batch AFTER UPDATE OF status ON deliveries
 WHEN NEW.status != OLD.status AND NEW.status IN ('sent','retry','failed') BEGIN
 INSERT INTO activity(kind,ref)
 SELECT CASE WHEN NEW.status='sent' THEN 'sent' ELSE 'mail_error' END,NEW.id
 WHERE OLD.status!='grouped' AND (NEW.status!='sent' OR
        NOT EXISTS (SELECT 1 FROM daily_mail WHERE delivery_id=NEW.id));
END;
"""


def read(store, key, default=None):
    row = store.one('SELECT value FROM monitor_state WHERE key=?', (key,))
    return json.loads(row['value']) if row else default


def write(store, key, value):
    with store.connect() as db:
        db.execute('INSERT OR REPLACE INTO monitor_state VALUES (?,?)', (key,json.dumps(value)))


def metrics(store, now):
    start = datetime.fromtimestamp(now, ZONE).replace(hour=0,minute=0,second=0,microsecond=0).timestamp()
    totals = {k:0 for k in ('found','completed','sent','collect_error','download_error','extract_error',
                           'asr_error','summary_error','mail_error')}
    for row in store.all('SELECT kind,count(*) n FROM activity WHERE at>=? AND at<? GROUP BY kind',
                         (start,start+86400)):
        totals[row['kind']] = row['n']
    return totals


def probes(store, settings):
    result = {}
    if os.getenv('MONITOR_FULL') or store.one("SELECT id FROM authors WHERE enabled AND provider='self_hosted'"):
        try:
            url = settings.get('collector')['base_url'].rstrip('/')+'/readyz'
            response = httpx.get(url,timeout=5,trust_env=False)
            result['dtk'] = response.status_code == 200 and response.json().get('status') == 'ok'
        except Exception:
            result['dtk'] = False
    if not os.getenv('MONITOR_FULL'):
        return result
    import redis
    import psycopg
    try:
        with redis.Redis(host='redis',password=os.environ['REDIS_PASSWORD'],socket_timeout=3,
                         socket_connect_timeout=3) as client:
            info = client.info('persistence')
            result['queue'] = client.llen('tasks:queue')
            memory = client.info('memory')
            if memory.get('maxmemory',0)>0:
                result['redis_memory'] = round(memory['used_memory']*100/memory['maxmemory'],1)
            result['redis'] = True
            result['persistence'] = all(info.get(k,'ok') == 'ok' for k in
                ('aof_last_write_status','aof_last_bgrewrite_status','rdb_last_bgsave_status'))
    except Exception:
        result['redis'] = False
    try:
        with psycopg.connect(host='postgres',user='dtk',dbname='dtk',password=os.environ['POSTGRES_PASSWORD'],
                             connect_timeout=4,options='-c default_transaction_read_only=on -c statement_timeout=4000') as db:
            count, oldest = db.execute("""SELECT count(*),extract(epoch from min(created_at))
                FROM tasks WHERE state IN ('queued','running')""").fetchone()
            result.update(postgres=True,queued=count,oldest=float(oldest or 0))
    except Exception:
        result['postgres'] = False
    return result


def observe(store, settings, now, probes=probes):
    values = probes(store, settings)
    from app.releases import check
    values['release'] = check(store,now)
    issues = {}
    from app.alerts import problems
    issues.update(problems(store,now))
    from app.identities import sample
    values['identity'], identity_issues = sample(store, settings, now)
    issues.update(identity_issues)
    for key, name in [('redis','Redis'),('postgres','PostgreSQL'),('dtk','DTK 采集服务'),('persistence','Redis 持久化')]:
        if values.get(key) is False:
            issues[key] = name+' 异常'
    row = store.one("SELECT value FROM runtime WHERE key='worker_heartbeat'")
    values['heartbeat'] = row['value'] if row else 0
    if now-values['heartbeat'] >= 90:
        issues['worker'] = 'Worker 心跳中断'
    depth = max(values.get('queue',0),values.get('queued',0))
    age = max(0,int(now-values['oldest'])) if values.get('oldest') else 0
    if depth >= 20 or age >= 300:
        issues['queue'] = f'DTK 任务积压 {depth} 条，最早已等待 {age} 秒'
    with store.connect() as db:
        db.executemany('INSERT OR REPLACE INTO runtime VALUES (?,?)',
                       [('dtk_queue_depth',depth),('dtk_queue_age',age),('monitor_heartbeat',now)])
        db.execute('DELETE FROM activity WHERE at < ?', (now-90*86400,))
    authors = store.all('SELECT id,last_polled,attempts,error,interval_seconds,created_at FROM authors WHERE enabled=1')
    stale = [str(a['id']) for a in authors if (a['attempts']>=3 and a['error']) or
             now-(a['last_polled'] or a['created_at']) > max(900,3*a['interval_seconds'])]
    if stale:
        issues['authors'] = '连续采集失败或长时间未成功检查，博主编号 '+', '.join(stale[:30])
    values['last_poll'] = max((a['last_polled'] or 0 for a in authors), default=0)
    values['authors'] = len(authors)
    usage = shutil.disk_usage(Path(store.path).parent)
    values['disk'] = round(usage.used/usage.total*100,1)
    if values['disk'] >= 85:
        issues['disk'] = f"长虹数据盘已用 {values['disk']}%，请检查日志和备份占用"
    if values.get('redis_memory',0) >= 85:
        issues['redis_memory'] = f"Redis 已用内存达到配置上限的 {values['redis_memory']}%"
    backup = Path(store.path).parent / 'backup-status.json'
    if backup.exists():
        try:
            state = json.loads(backup.read_text(encoding='utf-8'))
            last = float(state['last_success'] or 0)
            if not 0 <= last <= now+60:
                raise ValueError
            values['last_backup'] = last
            if state['error'] or now-last > 36*3600:
                issues['backup'] = '备份失败或超过 36 小时未成功，请检查宿主机备份任务'
        except (OSError, ValueError, KeyError, TypeError):
            issues['backup'] = '无法读取备份状态'
    snapshot = dict(at=now,issues=issues,values=values,today=metrics(store,now))
    write(store,'snapshot',snapshot)
    return snapshot


def status(store, now):
    from app.channels import failures
    data = read(store,'snapshot',{})
    fresh = 0 <= now-data.get('at',0) < 120 and bool(data)
    alerts = read(store,'alerts',{})
    mail_error = bool((alerts.get('enabled') and read(store,'alert_failure')) or
                      (alerts.get('report') and read(store,'report_failure')))
    failed = failures(store)
    return {'ok':fresh and not data.get('issues') and not mail_error and not failed,
            'fresh':fresh,'mail_error':mail_error,'channel_error':bool(failed)}


def main():
    from app.db import Store
    parser = argparse.ArgumentParser()
    parser.add_argument('--healthcheck',action='store_true')
    env=environment()
    store=Store(env['db_path'])
    if parser.parse_args().healthcheck:
        raise SystemExit(0 if status(store,time.time())['fresh'] else 1)
    settings=Settings(store,env['secret_key'])
    while True:
        try:
            from app.alerts import daily, dispatch
            snapshot=observe(store,settings,time.time())
            from app.channels import notify
            notify(store,settings,snapshot['issues'],time.time())
            dispatch(store,settings,snapshot['issues'],time.time())
            daily(store,settings,snapshot,snapshot['at'])
        except Exception as exc:
            logging.error('monitor: %s',type(exc).__name__)
        time.sleep(30)


if __name__ == '__main__':
    main()
