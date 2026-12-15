"""按日期补抓，仅为新视频记录单独保存投递策略。"""
from datetime import date, datetime, timedelta
import json
import time
import uuid
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException
from pydantic import BaseModel, Field, StrictBool

from app.integrations import DtkTaskPending
from app.security import safe_error


ZONE = ZoneInfo('Asia/Shanghai')


def init_db(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS replay_jobs (
            id INTEGER PRIMARY KEY, author_id INTEGER REFERENCES authors(id) ON DELETE SET NULL,
            name TEXT NOT NULL, source_id TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL,
            notify INTEGER NOT NULL, created_at REAL NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            lease_owner TEXT, lease_until REAL NOT NULL DEFAULT 0,
            attempts INTEGER NOT NULL DEFAULT 0, skipped INTEGER NOT NULL DEFAULT 0, error TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS replay_videos (
            video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
            job_id INTEGER NOT NULL REFERENCES replay_jobs(id)
        );
        CREATE INDEX IF NOT EXISTS replay_by_job ON replay_videos(job_id);
        CREATE TABLE IF NOT EXISTS replay_recipients (
            delivery_id INTEGER PRIMARY KEY REFERENCES deliveries(id) ON DELETE CASCADE,
            email TEXT NOT NULL
        );
    """)


def allow_delivery(db, video_id):
    row = db.execute("""SELECT notify FROM replay_videos v JOIN replay_jobs j ON j.id=v.job_id
                        WHERE v.video_id=?""", (video_id,)).fetchone()
    return row is None or bool(row['notify'])


def check_recipient(db, delivery, subscriber):
    row = db.execute('SELECT email FROM replay_recipients WHERE delivery_id=?', (delivery['id'],)).fetchone()
    return row is None or row['email'] == subscriber['email']


class Replay(BaseModel, extra='forbid'):
    author_id: int = Field(gt=0, le=2**63 - 1)
    start: date
    end: date
    notify: StrictBool = False


class Resend(BaseModel, extra='forbid'):
    video_id: int = Field(gt=0, le=2**63 - 1)
    subscriber_id: int = Field(gt=0, le=2**63 - 1)
    email: str
    confirm: StrictBool


def install(app, store, settings, admin):
    from app import history_export
    history_export.install(app, store, admin)

    @app.post('/api/admin/replays', dependencies=[Depends(admin)])
    def create(body: Replay):
        if not date(1970, 1, 1) <= body.start <= body.end <= datetime.now(ZONE).date():
            raise HTTPException(422, '请按时间顺序选择日期，结束日期不能晚于今天')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            author = db.execute('SELECT * FROM authors WHERE id=?', (body.author_id,)).fetchone()
            if not author:
                raise HTTPException(404, '博主不存在')
            if not author['enabled']:
                raise HTTPException(409, '请先启用博主')
            dates = body.start.isoformat(), body.end.isoformat()
            if db.execute("""SELECT 1 FROM replay_jobs WHERE author_id=? AND start=? AND end=?
                             AND status IN ('pending','processing')""", (body.author_id, *dates)).fetchone():
                raise HTTPException(409, '该时段已有补抓任务在排队或处理中')
            job = db.execute("""INSERT INTO replay_jobs(author_id,name,source_id,start,end,notify,created_at)
                                VALUES(?,?,?,?,?,?,?)""",
                             (body.author_id, author['name'], author['source_id'], *dates, body.notify, time.time()))
            return {'ok': True, 'id': job.lastrowid}

    @app.get('/api/admin/replays', dependencies=[Depends(admin)])
    def reports():
        return store.all("""
            WITH recent AS (SELECT * FROM replay_jobs ORDER BY id DESC LIMIT 30),
            videos_stats AS (
                SELECT r.job_id, count(*) added, sum(v.status='complete') completed, sum(v.status='failed') failed
                FROM recent j JOIN replay_videos r ON r.job_id=j.id JOIN videos v ON v.id=r.video_id GROUP BY r.job_id
            ), mail AS (
                SELECT r.job_id, count(*) total, sum(d.status='sent') sent, sum(d.status='failed') failed,
                       sum(d.status='cancelled') cancelled
                FROM recent j JOIN replay_videos r ON r.job_id=j.id JOIN deliveries d ON d.video_id=r.video_id
                GROUP BY r.job_id
            )
            SELECT j.id,j.name,j.start,j.end,j.notify,j.created_at,j.status,j.error,j.skipped,
                   coalesce(v.added,0) added, coalesce(v.completed,0) completed, coalesce(v.failed,0) failed,
                   coalesce(m.total,0) mail_total, coalesce(m.sent,0) mail_sent, coalesce(m.failed,0) mail_failed,
                   coalesce(m.cancelled,0) mail_cancelled
            FROM recent j LEFT JOIN videos_stats v ON v.job_id=j.id LEFT JOIN mail m ON m.job_id=j.id
            ORDER BY j.id DESC
        """)

    @app.get('/api/admin/replays/videos/{video_id}', dependencies=[Depends(admin)])
    def preview(video_id: int):
        if not 0 < video_id < 2**63:
            raise HTTPException(422, '视频编号无效')
        video = store.one("""SELECT id,author_id,author_name,title,published_at FROM videos
                             WHERE id=? AND status='complete'""", (video_id,))
        if not video:
            raise HTTPException(404, '找不到已完成的视频，请检查前台详情页编号')
        return video

    @app.post('/api/admin/replays/resend', dependencies=[Depends(admin)])
    def resend(body: Resend):
        if not body.confirm:
            raise HTTPException(422, '请确认补发邮件')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            video = db.execute('SELECT author_id,status FROM videos WHERE id=?', (body.video_id,)).fetchone()
            sub = db.execute('SELECT * FROM subscribers WHERE id=?', (body.subscriber_id,)).fetchone()
            if not video or not sub:
                raise HTTPException(404, '视频或订阅者不存在')
            if db.execute('SELECT 1 FROM removed_authors WHERE author_id=?', (video['author_id'],)).fetchone():
                raise HTTPException(409, '博主已移除，请重新添加后再补发')
            if video['status'] != 'complete':
                raise HTTPException(409, '视频尚未处理完成')
            scope = json.loads(sub['author_ids'])
            if not sub['enabled'] or sub['email'] != body.email or (scope and video['author_id'] not in scope):
                raise HTTPException(409, '请确认邮箱已启用并订阅了该博主')
            result = db.execute("""
                INSERT INTO deliveries(video_id,subscriber_id,email) VALUES(?,?,?)
                ON CONFLICT(video_id,subscriber_id) DO UPDATE SET
                    status='pending',attempts=0,next_run=0,error='',email=excluded.email,lease_owner=NULL,lease_until=0
                WHERE deliveries.status IN ('sent','failed','cancelled') RETURNING id
            """, (body.video_id, body.subscriber_id, body.email)).fetchone()
            if not result:
                raise HTTPException(409, '该收件人已有投递任务，请勿重复补发')
            db.execute('INSERT OR REPLACE INTO replay_recipients(delivery_id,email) VALUES(?,?)',
                       (result['id'], body.email))
            return {'ok': True, 'id': result['id']}


def step(store, settings, integrations):
    owner = uuid.uuid4().hex
    with store.connect() as db:
        now = time.time()
        job = db.execute("""
            UPDATE replay_jobs SET status='processing',error='',lease_owner=?,lease_until=?,attempts=attempts+1 WHERE id=(
                SELECT id FROM replay_jobs WHERE status IN ('pending','processing') AND lease_until<=?
                ORDER BY id LIMIT 1
            ) RETURNING *
        """, (owner, now + 300, now)).fetchone()
        if not job:
            return False
    try:
        start = datetime.fromisoformat(job['start']).replace(tzinfo=ZONE).timestamp()
        stop = (datetime.fromisoformat(job['end']).replace(tzinfo=ZONE) + timedelta(days=1)).timestamp()
        author = store.one('SELECT * FROM authors WHERE id=? AND source_id=? AND enabled=1',
                           (job['author_id'], job['source_id']))
        if not author:
            raise ValueError('博主已停用或变更')
        # 覆盖正常轮询的翻页截止时间，保留数据库中的基线和租约。
        author.update(initialized=1, baseline_at=start, poll_cutoff=start, last_polled=None)
        posts = integrations.fetch_posts(author, {**settings.get('collector'), '_store': store})
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not db.execute('SELECT 1 FROM replay_jobs WHERE id=? AND lease_owner=?', (job['id'], owner)).fetchone():
                return True
            if not db.execute('SELECT 1 FROM authors WHERE id=? AND source_id=? AND enabled=1',
                              (job['author_id'], job['source_id'])).fetchone():
                raise ValueError('博主已停用或变更')
            skipped = 0
            for post in posts:
                if not start <= post['published_at'] < stop:
                    continue
                video = db.execute("""
                    INSERT INTO videos(video_id,author_id,author_name,published_at,title,url,media_url)
                    VALUES(?,?,?,?,?,?,?) ON CONFLICT(video_id) DO NOTHING RETURNING id
                """, (post['video_id'], job['author_id'], post.get('author_name') or author['name'],
                      post['published_at'], post['title'], post['url'], post['media_url'])).fetchone()
                if video:
                    db.execute('INSERT INTO replay_videos(video_id,job_id) VALUES(?,?)', (video['id'], job['id']))
                else:
                    skipped += 1
            db.execute("""UPDATE replay_jobs SET status='complete',skipped=?,lease_until=0,lease_owner=NULL,error=''
                          WHERE id=?""", (skipped, job['id']))
    except Exception as exc:
        pending = isinstance(exc, DtkTaskPending) and job['attempts'] < 5
        retry_at = time.time() + 30 * 2 ** job['attempts'] if pending else 0
        with store.connect() as db:
            db.execute("""UPDATE replay_jobs SET status=?,error=?,lease_owner=NULL,lease_until=?
                          WHERE id=? AND lease_owner=?""",
                       ('pending' if pending else 'failed', safe_error(exc), retry_at, job['id'], owner))
    return True
