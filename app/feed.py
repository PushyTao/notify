"""公开记录筛选。日期按北京时间整天计算。"""
from datetime import datetime, timedelta
import re
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from fastapi import HTTPException


FIELDS = {'all': '全部内容', 'title': '标题', 'summary': '总结', 'transcript': '原文', 'code': '股票代码'}
STANCES = ('偏多', '偏空', '中性', '观望')


def _midnight(value):
    try:
        return datetime.strptime(value, '%Y-%m-%d').replace(tzinfo=ZoneInfo('Asia/Shanghai')).timestamp()
    except (ValueError, OverflowError, OSError):
        raise HTTPException(422, '日期无效，请使用年-月-日') from None


def search(store, page, author_id, query):
    filters = {key: query.get(key, '').strip() for key in ('field', 'q', 'start', 'end', 'sector', 'stance')}
    field = filters['field'] or 'all'
    q = filters['q']
    if field not in FIELDS or len(q) > 128 or len(filters['sector']) > 50:
        raise HTTPException(422, '搜索范围无效或关键词过长')
    if filters['stance'] and filters['stance'] not in STANCES:
        raise HTTPException(422, '请选择有效的情绪')
    conditions = ["v.status='complete'"]
    params = []
    if author_id is not None:
        if not 0 < author_id < 2**63:
            raise HTTPException(422, '博主编号无效')
        conditions.append('v.author_id=?')
        params.append(author_id)
    if q:
        columns = ('title', 'summary', 'transcript') if field in ('all', 'code') else (field,)
        if field == 'code':
            if not re.fullmatch('[0-9]{6}', q):
                raise HTTPException(422, '股票代码请输入 6 位数字')
            pattern = "' ' || v.{} || ' ' GLOB ?"
            term = f'*[^0-9]{q}[^0-9]*'
        else:
            pattern, term = 'instr(lower(v.{}),lower(?)) > 0', q
        conditions.append('(' + ' OR '.join(pattern.format(col) for col in columns) + ')')
        params.extend([term] * len(columns))
    start = _midnight(filters['start']) if filters['start'] else None
    end = _midnight(filters['end']) if filters['end'] else None
    if start is not None and end is not None and start > end:
        raise HTTPException(422, '开始日期不能晚于结束日期')
    if start is not None:
        conditions.append('v.published_at >= ?')
        params.append(start)
    if end is not None:
        conditions.append('v.published_at < ?')
        params.append(end + timedelta(days=1).total_seconds())
    source = 'videos v'
    if filters['sector'] or filters['stance']:
        if store.one("SELECT 1 FROM sqlite_master WHERE type='table' AND name='research_opinions'"):
            source += ' JOIN research_opinions o ON o.video_id=v.id'
            if filters['sector']:
                conditions.append('instr(o.sector, ?) > 0')
                params.append(filters['sector'])
            if filters['stance']:
                conditions.append('o.stance=?')
                params.append(filters['stance'])
        else:
            conditions.append('0')
    clause = f"FROM {source} WHERE " + ' AND '.join(conditions)
    total = store.one(f'SELECT COUNT(*) n {clause}', params)['n']
    pages = max(1, (total+9)//10)
    page = min(max(page, 1), pages)
    records = store.all(f"""SELECT v.id,v.author_name,v.published_at,v.title,v.url,v.transcript,v.summary
                            {clause} ORDER BY v.published_at DESC,v.id DESC LIMIT 10 OFFSET ?""",
                        [*params, (page-1)*10])
    suffix = urlencode({key:value for key,value in filters.items() if value and (key != 'field' or value != 'all')})
    return dict(records=records, page=page, pages=pages, total=total, author_id=author_id or '',
                authors=store.all('SELECT id,name FROM authors ORDER BY name'), fields=FIELDS, stances=STANCES,
                filters=filters, suffix=suffix)
