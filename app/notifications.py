"""阅读重点和订阅者的通知偏好。"""
from datetime import datetime
from functools import lru_cache
import json
import re
from typing import Annotated, Literal
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException
from markupsafe import Markup, escape
from pydantic import Field, StringConstraints, field_validator

from app.markdown import render_markdown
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


def init_db(db):
    db.execute("""CREATE TABLE IF NOT EXISTS notification_preferences (
                  subscriber_id INTEGER PRIMARY KEY REFERENCES subscribers(id) ON DELETE CASCADE,
                  value TEXT NOT NULL)""")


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
