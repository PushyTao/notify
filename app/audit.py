"""记录路由模板、数字编号和结果，不记录正文、地址参数或会话。"""
import logging
import sqlite3
import time

from fastapi import Depends
from starlette.concurrency import run_in_threadpool


def record(store,method,route,target,status):
    try:
        now = time.time()
        with store.connect() as db:
            db.execute('INSERT INTO audit_events(at,method,route,target,status) VALUES(?,?,?,?,?)',
                       (now,method,route,target,status))
            db.execute('DELETE FROM audit_events WHERE at<?',(now-90*86400,))
    except sqlite3.Error as exc:
        logging.error('无法保存操作记录 %s',type(exc).__name__)


def install(app,store,admin):
    with store.connect() as db:
        db.executescript("""
          CREATE TABLE IF NOT EXISTS audit_events (
            id INTEGER PRIMARY KEY, at REAL, method TEXT, route TEXT, target TEXT, status INTEGER
          );
          CREATE INDEX IF NOT EXISTS audit_time ON audit_events(at);
        """)

    @app.middleware('http')
    async def audit(request,call_next):
        response = await call_next(request)
        route = getattr(request.scope.get('route'),'path','')
        login = route=='/api/login' and response.status_code==200
        action = request.method in ('PUT','POST','DELETE','PATCH') or route=='/api/admin/history/export'
        if login or (action and getattr(request.state,'admin',False)):
            values = request.path_params
            target = ','.join(str(v) for v in values.values() if str(v).isascii() and str(v).isdigit())[:60]
            if values.get('group') in ('prompt','smtp','collector','asr'):
                target = values['group']
            await run_in_threadpool(record,store,request.method,route,target,response.status_code)
        return response

    @app.get('/api/admin/audit',dependencies=[Depends(admin)])
    def recent():
        return store.all('SELECT * FROM audit_events WHERE at>=? ORDER BY id DESC LIMIT 100',
                         (time.time()-90*86400,))
