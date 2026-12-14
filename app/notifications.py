"""阅读重点和订阅者的通知偏好。"""
from functools import lru_cache
import json
import re
from typing import Annotated

from fastapi import Depends, HTTPException
from markupsafe import Markup, escape
from pydantic import Field, StringConstraints

from app.markdown import render_markdown
from app.schemas import StrictModel


class Keywords(StrictModel):
    keywords: list[Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]] = Field(
        default_factory=list, max_length=100)


def init_db(db):
    db.execute("""CREATE TABLE IF NOT EXISTS notification_preferences (
                  subscriber_id INTEGER PRIMARY KEY REFERENCES subscribers(id) ON DELETE CASCADE,
                  value TEXT NOT NULL)""")


def options(store):
    row = store.one("SELECT value FROM settings WHERE key='notifications'")
    return Keywords.model_validate_json(row['value']) if row else Keywords()


def preference(db, subscriber_id):
    row = db.execute('SELECT value FROM notification_preferences WHERE subscriber_id=?', (subscriber_id,)).fetchone()
    return Keywords.model_validate_json(row['value']) if row else Keywords()


def install(app, store, admin):
    @app.get('/api/admin/notifications', dependencies=[Depends(admin)])
    def view():
        rows = store.all('SELECT * FROM notification_preferences')
        return {'global': options(store), 'subscribers': {r['subscriber_id']: json.loads(r['value']) for r in rows}}

    @app.put('/api/admin/notifications', dependencies=[Depends(admin)])
    def save(body: Keywords):
        with store.connect() as db:
            db.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('notifications',?)",
                       (body.model_dump_json(),))
        return {'ok': True}

    @app.put('/api/admin/notifications/{subscriber_id}', dependencies=[Depends(admin)])
    def update(subscriber_id: int, body: Keywords):
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if not 0 < subscriber_id < 2**63 or not db.execute('SELECT 1 FROM subscribers WHERE id=?',
                                                               (subscriber_id,)).fetchone():
                raise HTTPException(404, '订阅者不存在')
            db.execute('INSERT OR REPLACE INTO notification_preferences(subscriber_id,value) VALUES(?,?)',
                       (subscriber_id, body.model_dump_json()))
        return {'ok': True}


def matches(words, record):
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
