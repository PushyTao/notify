"""管理员导出已发布记录。CSV 供表格软件阅读，JSON 保留原始文本。"""
import csv
from datetime import date, datetime, timedelta
import io
import json
import re
from typing import Literal
from zoneinfo import ZoneInfo

from fastapi import Depends, HTTPException
from fastapi.responses import StreamingResponse

ZONE = ZoneInfo('Asia/Shanghai')
HEADINGS = ('更新时间', '博主名称', '总结内容', '内容全文', '原视频标题', '原视频链接')


def _csv_text(text):
    # 防止电子表格忽略前导空格、控制字符或 BOM 后将内容解析为公式。
    if re.match(r'^[\t\r\n]|^[\s\x00-\x1f\ufeff]*[=+@＝＋－＠-]', text):
        return "'" + text
    return text


def _batches(store, conditions, params):
    # 每次只读取一页。使用发布时间和主键翻页，避免越往后 OFFSET 扫描越慢。
    cursor = ()
    while True:
        limit = ' AND (published_at,id)<(?,?)' if cursor else ''
        rows = store.all("""SELECT id,video_id,author_id,published_at,author_name,summary,transcript,title,url
                            FROM videos WHERE """ + ' AND '.join(conditions) + limit +
                         ' ORDER BY published_at DESC,id DESC LIMIT 100', (*params, *cursor))
        if not rows:
            return
        yield rows
        cursor = rows[-1]['published_at'], rows[-1]['id']


def _csv(batches):
    stream = io.StringIO(newline='')
    writer = csv.writer(stream, quoting=csv.QUOTE_ALL)
    writer.writerow(HEADINGS)
    yield '\ufeff' + stream.getvalue()
    for rows in batches:
        stream.seek(0)
        stream.truncate()
        for row in rows:
            timestamp = datetime.fromtimestamp(row['published_at'], ZONE).strftime('%Y-%m-%d %H:%M:%S')
            fields = (row[k] for k in ('author_name', 'summary', 'transcript', 'title', 'url'))
            writer.writerow([timestamp, *map(_csv_text, fields)])
        yield stream.getvalue()


def _json(batches):
    yield '['
    separator = ''
    for rows in batches:
        yield separator + json.dumps(rows, ensure_ascii=False, allow_nan=False)[1:-1]
        separator = ','
    yield ']'


def install(app, store, admin):
    @app.get('/api/admin/history/export', dependencies=[Depends(admin)])
    def download(format: Literal['csv', 'json'] = 'csv', author_id: str = '', start: str = '', end: str = ''):
        conditions, params = ["status='complete'"], []
        try:
            if author_id:
                if not 0 < int(author_id) < 2**63:
                    raise ValueError
                conditions.append('author_id=?')
                params.append(int(author_id))
            first = date.fromisoformat(start) if start else None
            last = date.fromisoformat(end) if end else None
            if first and last and first > last:
                raise ValueError
            if first:
                conditions.append('published_at>=?')
                params.append(datetime.combine(first, datetime.min.time(), ZONE).timestamp())
            if last and last < date.max:
                conditions.append('published_at<?')
                params.append(datetime.combine(last + timedelta(days=1), datetime.min.time(), ZONE).timestamp())
        except (ValueError, OverflowError, OSError):
            raise HTTPException(422, '请核对博主和导出日期范围') from None
        batches = _batches(store, conditions, params)
        stream, mime = (_csv, 'text/csv') if format == 'csv' else (_json, 'application/json')
        headers = {'Content-Disposition': f'attachment; filename="notify-history.{format}"'}
        return StreamingResponse(stream(batches), media_type=mime, headers=headers)
