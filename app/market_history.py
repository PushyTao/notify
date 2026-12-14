"""只使用视频发布前已写入的行情，保留关联记录与每日收盘。"""
from datetime import datetime
import json

from app.market import SHANGHAI, _age_message


SCHEMA = """
CREATE TABLE IF NOT EXISTS market_history(
 captured REAL PRIMARY KEY, day TEXT NOT NULL, minute TEXT NOT NULL,
 payload TEXT NOT NULL, closing INTEGER NOT NULL DEFAULT 0
);
CREATE UNIQUE INDEX IF NOT EXISTS market_day_close ON market_history(day) WHERE closing=1;
CREATE TABLE IF NOT EXISTS market_anchor(
 video_id INTEGER PRIMARY KEY REFERENCES videos(id) ON DELETE CASCADE,
 captured REAL NOT NULL REFERENCES market_history(captured)
);
CREATE INDEX IF NOT EXISTS market_anchor_time ON market_anchor(captured);
CREATE TRIGGER IF NOT EXISTS video_market_anchor AFTER INSERT ON videos BEGIN
 INSERT INTO market_anchor(video_id,captured)
 SELECT NEW.id,captured FROM market_history
 WHERE captured BETWEEN NEW.published_at-1800 AND NEW.published_at
 ORDER BY captured DESC LIMIT 1;
END;
"""


def capture(db, accepted, now):
    # 以同一分钟的上证指数为参考，避免拼接不同时间或失败回退的行情。
    base = accepted.get('shanghai')
    if not base or base.get('status') != 'ready' or not base.get('price'):
        return
    day, minute = base['trade_date'], base['as_of']
    observed = datetime.fromtimestamp(now, SHANGHAI)
    if (day, minute) > (observed.date().isoformat(), observed.strftime('%H:%M')):
        return
    if _age_message({**base, 'fetched_at': now}, now)[0]:
        return
    fields = ('name', 'code', 'source', 'price', 'change_pct', 'amount_yi', 'delta_yi')
    items = {key: {field: item.get(field) for field in fields} for key,item in accepted.items()
             if item.get('status') == 'ready' and (item.get('trade_date'), item.get('as_of')) == (day, minute)}
    db.execute('INSERT OR IGNORE INTO market_history(captured,day,minute,payload) VALUES(?,?,?,?)',
               (now, day, minute, json.dumps(items, ensure_ascii=False, separators=(',', ':'))))
    if minute == '15:00':
        # 同一天只保留覆盖品种最全的一次收盘记录。
        prior = db.execute('SELECT payload FROM market_history WHERE day=? AND closing=1', (day,)).fetchone()
        if not prior or len(items) > len(json.loads(prior['payload'])):
            db.execute('UPDATE market_history SET closing=0 WHERE day=? AND closing=1', (day,))
            db.execute('UPDATE market_history SET closing=1 WHERE captured=?', (now,))
    db.execute("""DELETE FROM market_history WHERE captured < ? AND closing=0
                  AND NOT EXISTS(SELECT 1 FROM market_anchor a WHERE a.captured=market_history.captured)""",
               (now - 7*86400,))


def review(store, video):
    snapshot = store.one("""SELECT h.* FROM market_anchor a JOIN market_history h ON h.captured=a.captured
                            WHERE a.video_id=? AND h.captured<=?""", (video['id'], video['published_at']))
    if not snapshot:
        return None
    published = datetime.fromtimestamp(video['published_at'], SHANGHAI)
    if _age_message({'trade_date':snapshot['day'], 'as_of':snapshot['minute'],
                     'fetched_at': snapshot['captured']}, video['published_at'])[0]:
        return None
    closes = store.all('SELECT day,payload FROM market_history WHERE day>? AND closing=1 ORDER BY day LIMIT 5',
                       (published.date().isoformat(),))
    selected = []
    for n in (1, 3, 5):
        close = closes[n-1] if len(closes) >= n else None
        selected.append(dict(n=n, day=close['day'] if close else None,
                             prices=json.loads(close['payload']) if close else {}))
    items = json.loads(snapshot['payload'])
    total = items.pop('total', None)
    rows = []
    for key, item in items.items():
        if not item['price']:
            continue
        item['changes'] = []
        for close in selected:
            later = close['prices'].get(key)
            comparable = (later and later['price'] and later['source'] == item['source']
                          and later['code'] == item['code'])
            item['changes'].append((later['price']/item['price']-1)*100 if comparable else None)
        rows.append(item)
    return dict(day=snapshot['day'], minute=snapshot['minute'], captured=snapshot['captured'],
                rows=rows, closes=selected, total=total)
