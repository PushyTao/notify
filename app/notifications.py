"""阅读重点和订阅者的通知偏好。"""
from datetime import datetime, timedelta
from functools import lru_cache
import json
import re
from time import time as now
from typing import Annotated, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException
from markupsafe import Markup, escape
from pydantic import Field, StringConstraints, field_validator

from app.markdown import render_markdown
from app.db import assert_owner
from app.schemas import StrictModel, http_url

ZONE = ZoneInfo('Asia/Shanghai')


class Keywords(StrictModel):
    keywords: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=100)


class MailOptions(Keywords):
    subject: str = Field(default='长虹 · 视频更新：{author}', min_length=1, max_length=200)
    site_url: str = Field(default='', max_length=2000)
    content: Literal['full', 'summary'] = 'full'

    @field_validator('subject')
    @classmethod
    def valid_subject(cls, value):
        if not value.strip() or re.search(r'[{}\x00-\x1f]', re.sub(r'{(author|date|title)}', '', value)):
            raise ValueError('主题包含无效占位符或控制字符')
        return value

    @field_validator('site_url')
    @classmethod
    def valid_site(cls, value):
        if urlparse(value).query or re.search(r'[\s\\?#]', value):
            raise ValueError('请使用站点根地址')
        return http_url(value, allow_empty=True)


class SubscriberOptions(Keywords):
    content: Literal['default', 'full', 'summary'] = 'default'
    mode: Literal['instant', 'daily'] = 'instant'
    at: str = Field(default='18:00', pattern=r'^([01][0-9]|2[0-3]):[0-5][0-9]$')


def init_db(db):
    db.execute("""CREATE TABLE IF NOT EXISTS notification_preferences (
                  subscriber_id INTEGER PRIMARY KEY REFERENCES subscribers(id) ON DELETE CASCADE,
                  value TEXT NOT NULL)""")
    db.executescript("""
        CREATE TABLE IF NOT EXISTS daily_mail (
            delivery_id INTEGER PRIMARY KEY REFERENCES deliveries(id) ON DELETE CASCADE,
            leader INTEGER NOT NULL REFERENCES deliveries(id) ON DELETE CASCADE,
            due REAL NOT NULL, recipient TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS daily_leader ON daily_mail(leader);
        CREATE INDEX IF NOT EXISTS daily_due ON daily_mail(due);
        CREATE TRIGGER IF NOT EXISTS release_daily_mail AFTER UPDATE OF status ON deliveries
        WHEN NEW.status='failed' AND EXISTS(SELECT 1 FROM daily_mail WHERE leader=NEW.id)
        BEGIN
            UPDATE deliveries SET status='failed',error=NEW.error,attempts=NEW.attempts
            WHERE status='grouped' AND id IN (SELECT delivery_id FROM daily_mail WHERE leader=NEW.id);
            DELETE FROM daily_mail WHERE leader=NEW.id;
        END;
    """)


def options(store):
    row = store.one("SELECT value FROM settings WHERE key='notifications'")
    return MailOptions.model_validate_json(row['value']) if row else MailOptions()


def preference(db, subscriber_id):
    row = db.execute('SELECT value FROM notification_preferences WHERE subscriber_id=?', (subscriber_id,)).fetchone()
    return SubscriberOptions.model_validate_json(row['value']) if row else SubscriberOptions()


def install(app, store, admin):
    @app.get('/api/admin/notifications', dependencies=[Depends(admin)])
    def view():
        rows = store.all('SELECT * FROM notification_preferences')
        return {'global': options(store), 'subscribers': {r['subscriber_id']: json.loads(r['value']) for r in rows}}

    @app.put('/api/admin/notifications', dependencies=[Depends(admin)])
    def save(body: MailOptions):
        with store.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('notifications',?)",
                       (body.model_dump_json(),))
        return {'ok': True}

    @app.put('/api/admin/notifications/{subscriber_id}', dependencies=[Depends(admin)])
    def update(subscriber_id: int, body: SubscriberOptions):
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not 0 < subscriber_id < 2**63 or not db.execute('SELECT 1 FROM subscribers WHERE id=?',
                                                               (subscriber_id,)).fetchone():
                raise HTTPException(404, '订阅者不存在')
            db.execute('INSERT OR REPLACE INTO notification_preferences(subscriber_id,value) VALUES(?,?)',
                       (subscriber_id, body.model_dump_json()))
        return {'ok': True}


def matches(words, record):
    if not words:
        return []
    text = '\n'.join(record[k] for k in ('title', 'summary', 'transcript')).casefold()
    return [word for word in words if word.casefold() in text]


@lru_cache(maxsize=64)
def _pattern(words):
    return re.compile('(' + '|'.join(map(re.escape, sorted(words, key=len, reverse=True))) + ')', re.I)


def highlight(text, words):
    if not words:
        return escape(text)
    parts = _pattern(tuple(words)).split(text)
    return Markup('').join(Markup('<mark>{}</mark>').format(part) if i % 2 else escape(part)
                           for i, part in enumerate(parts))


def decorate(records, store, request):
    keywords = options(store).keywords
    query = request.query_params.get('q', '').strip()[:128]
    field = request.query_params.get('field', 'all')
    for record in records:
        hits = matches(keywords, record)
        if hits:
            record['important'] = True
        for key in ('title', 'summary', 'transcript'):
            words = hits + ([query] if query and field in ('all', 'code', key) else [])
            if not words:
                continue
            if key == 'summary':
                record['summary_html'] = render_markdown(record[key], lambda text: highlight(text, words))
            else:
                record[key] = highlight(record[key], words)


def mail_options(store, subscriber):
    cfg = options(store)
    if subscriber.content != 'default':
        cfg.content = subscriber.content
    cfg.keywords = list(dict.fromkeys(cfg.keywords + subscriber.keywords))
    return cfg


def mail_parts(record, cfg):
    posted = datetime.fromtimestamp(record['published_at'], ZONE)
    author, title = record['author_name'].strip(), record['title'].strip()
    hits = matches(cfg.keywords, record)
    subject = cfg.subject.format(author=author[:120], title=title, date=posted.date().isoformat())
    subject = ('【重点】' if hits else '') + ' '.join(subject.split())[:240]
    fields = [('更新时间', posted.strftime('%Y-%m-%d %H:%M:%S')), ('博主名称', author),
              ('总结内容', record['summary'].strip())]
    if cfg.content == 'full':
        fields.append(('内容全文', record['transcript'].strip()))
    fields.extend([('原视频标题', title), ('原视频链接', record['url'])])
    if cfg.site_url and record.get('id'):
        fields.append(('查看详情', f"{cfg.site_url}/records/{record['id']}"))
    plain = '\n\n'.join(f'{label}：\n{value}' for label, value in fields)
    html = []
    for label, value in fields:
        if label == '总结内容':
            text = render_markdown(value, lambda s: highlight(s, hits))
        elif label in ('原视频链接', '查看详情'):
            text = Markup('<a href="{}">{}</a>').format(value, value)
        else:
            text = highlight(value, hits)
        style = 'normal' if label == '总结内容' else 'pre-wrap'
        html.append(f'<dt style="font-weight:bold">{label}</dt><dd style="white-space:{style}">{text}</dd>')
    return subject, plain, '<dl>' + ''.join(html) + '</dl>'


def enqueue(db, subscriber, record):
    prefs = preference(db, subscriber['id'])
    if prefs.keywords and not matches(prefs.keywords, record):
        return
    due = 0
    leader = None
    if prefs.mode == 'daily':
        current = datetime.fromtimestamp(now(), ZONE)
        hour, minute = map(int, prefs.at.split(':'))
        target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        due = (target if target > current else target + timedelta(days=1)).timestamp()
        leader = db.execute("""SELECT d.id FROM daily_mail m JOIN deliveries d ON d.id=m.delivery_id
                               WHERE m.due=? AND d.subscriber_id=? AND d.status='pending'
                               AND m.recipient=? AND m.leader=d.id""",
                            (due, subscriber['id'], subscriber['email'])).fetchone()
    delivery = db.execute("""INSERT OR IGNORE INTO deliveries(video_id,subscriber_id,email,status,next_run)
                             VALUES(?,?,?,?,?) RETURNING id""", (record['id'], subscriber['id'], subscriber['email'],
                             'grouped' if leader else 'pending', due)).fetchone()
    if due and delivery:
        db.execute('INSERT INTO daily_mail(delivery_id,leader,due,recipient) VALUES(?,?,?,?)',
                   (delivery['id'], (leader or delivery)['id'], due, subscriber['email']))


def cancel_author_mail(db, author_id):
    """在移除博主的事务中取消待发邮件，保留同批其他博主的投递时间和重试次数。"""
    batches = db.execute("""
        SELECT DISTINCT m.leader, task.status, task.next_run, task.attempts, task.lease_until
        FROM videos v JOIN deliveries d ON d.video_id=v.id
        LEFT JOIN daily_mail m ON m.delivery_id=d.id
        JOIN deliveries task ON task.id=coalesce(m.leader,d.id)
        WHERE v.author_id=? AND d.status IN ('pending','retry','processing','grouped')
    """, (author_id,)).fetchall()
    for batch in batches:
        if batch['status']=='processing' and batch['lease_until']>now():
            raise HTTPException(409, '该博主的邮件正在发送，请稍后再移除')
    db.execute("""UPDATE deliveries SET status='cancelled',error='已移除博主',lease_owner=NULL,lease_until=0
                  WHERE video_id IN (SELECT id FROM videos WHERE author_id=?)
                  AND status IN ('pending','retry','processing','grouped')""", (author_id,))
    db.execute("""DELETE FROM daily_mail WHERE delivery_id IN (
                  SELECT d.id FROM deliveries d JOIN videos v ON v.id=d.video_id WHERE v.author_id=?)""",
               (author_id,))
    for batch in batches:
        leader = batch['leader']
        if leader is None:
            continue
        # 首条投递承担整批调度。移除首条时由剩余记录接替。
        next_id = db.execute('SELECT min(delivery_id) FROM daily_mail WHERE leader=?',(leader,)).fetchone()[0]
        if next_id is not None and next_id != leader:
            db.execute('UPDATE daily_mail SET leader=? WHERE leader=?',(next_id,leader))
            db.execute("""UPDATE deliveries SET status=?,next_run=?,attempts=? WHERE id=?""",
                       ('retry' if batch['status']=='retry' else 'pending',
                        batch['next_run'],batch['attempts'],next_id))


def deliver_daily(store, settings, delivery, sender):
    # 仅首条记录由 Worker 领取租约。自动重试时保留同一批次，重新核对每条订阅。
    batch = store.one('SELECT * FROM daily_mail WHERE delivery_id=?', (delivery['id'],))
    if not batch:
        return False
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        sub = db.execute('SELECT * FROM subscribers WHERE id=?', (delivery['subscriber_id'],)).fetchone()
        if not sub:
            return True
        assert_owner(db, 'deliveries', delivery)
        if not sub['enabled']:
            db.execute("UPDATE deliveries SET status='pending',lease_owner=NULL,lease_until=0 WHERE id=?",
                       (delivery['id'],))
            return True
        scope = json.loads(sub['author_ids'])
        prefs = preference(db, sub['id'])
        entries, updates = [], []
        for row in db.execute("""SELECT v.*,m.delivery_id FROM daily_mail m JOIN deliveries d ON d.id=m.delivery_id
                                 JOIN videos v ON d.video_id=v.id WHERE m.leader=? AND d.subscriber_id=?
                                 ORDER BY v.published_at,v.id""", (delivery['id'], sub['id'])):
            allowed = (sub['email'] == batch['recipient'] and row['status'] == 'complete'
                       and (not scope or row['author_id'] in scope)
                       and (not prefs.keywords or matches(prefs.keywords, row)))
            if allowed:
                entries.append(dict(row))
            updates.append(('sent' if allowed else 'cancelled', '' if allowed else '收件地址或订阅范围变更',
                            delivery['attempts'], row['delivery_id']))
    if entries:
        day = datetime.fromtimestamp(batch['due'], ZONE).date().isoformat()
        digest = {'video_id': f"daily-{delivery['id']}-{day}", 'entries': entries, 'day': day}
        sender(sub['email'], digest, {**settings.get('smtp'), 'options': mail_options(store, prefs)})
    with store.connect() as db:
        db.execute('BEGIN IMMEDIATE')
        assert_owner(db, 'deliveries', delivery)
        if entries:
            db.execute("INSERT INTO activity(kind,ref) VALUES('sent',?)", (delivery['id'],))
        db.executemany("""UPDATE deliveries SET status=?,error=?,attempts=?,lease_owner=NULL,lease_until=0
                          WHERE id=?""", updates)
        db.execute('DELETE FROM daily_mail WHERE leader=?', (delivery['id'],))
    return True
