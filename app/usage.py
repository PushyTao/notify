"""Aggregate provider usage by China day, without request or response contents."""
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
import logging
import wave

from fastapi import Depends
from pydantic import Field

from app.monitor import ZONE, read, write
from app.schemas import StrictModel

scope = ContextVar('usage',default=None)
SCHEMA = """
CREATE TABLE IF NOT EXISTS usage_day (
 day TEXT, stage TEXT, model TEXT, calls INTEGER, tokens_in INTEGER, tokens_out INTEGER,
 seconds REAL, missing INTEGER, PRIMARY KEY(day,stage,model)
);
"""


@contextmanager
def metering(store,stage):
    requests = []
    token = scope.set((store,stage,requests))
    try:
        yield requests
    finally:
        scope.reset(token)


def record(model,response,seconds=0,wav=None):
    if scope.get() is None:
        return
    store,stage,requests = scope.get()
    try:
        if wav is not None:
            with wave.open(str(wav),'rb') as audio:
                seconds = audio.getnframes()/audio.getframerate()
        data = response.get('usage')
        data = data if isinstance(data,dict) else {}
        counts = [data.get('prompt_tokens',data.get('input_tokens')),
                  data.get('completion_tokens',data.get('output_tokens'))]
        def number(value):
            return value if type(value) is int and 0 <= value <= 10**10 else None

        missing = any(number(v) is None for v in counts)
        choices = response.get('choices')
        first = choices[0] if isinstance(choices, list) and choices else {}
        reason = first.get('finish_reason') if isinstance(first, dict) else None
        if reason not in (None, 'stop', 'length', 'content_filter', 'repetition_truncation', 'tool_calls'):
            reason = 'other'
        detail = data.get('completion_tokens_details')
        reasoning = number(detail.get('reasoning_tokens')) if isinstance(detail, dict) else None
        if reason or data:
            requests.append(dict(reason=reason, input=number(counts[0]), output=number(counts[1]), reasoning=reasoning))
        day = datetime.now(ZONE).date().isoformat()
        with store.connect() as db:
            db.execute("""INSERT INTO usage_day VALUES(?,?,?,1,?,?,?,?)
              ON CONFLICT(day,stage,model) DO UPDATE SET calls=calls+1,
              tokens_in=tokens_in+excluded.tokens_in,tokens_out=tokens_out+excluded.tokens_out,
              seconds=seconds+excluded.seconds,missing=missing+excluded.missing""",
              (day,stage,model,*(counts if not missing else [0,0]),seconds,int(missing)))
    except Exception as exc:
        logging.warning('用量统计失败 %s',type(exc).__name__)


class Rate(StrictModel):
    model: str = Field(min_length=1,max_length=200)
    input: float = Field(default=0,ge=0,le=1000000)
    output: float = Field(default=0,ge=0,le=1000000)
    minute: float = Field(default=0,ge=0,le=1000000)


def totals(store):
    month = datetime.now(ZONE).strftime('%Y-%m')
    rates = read(store,'rates',{})
    rows = store.all("""SELECT stage,model,sum(calls) calls,sum(tokens_in) tokens_in,sum(tokens_out) tokens_out,
               sum(seconds) seconds,sum(missing) missing FROM usage_day WHERE substr(day,1,7)=?
               GROUP BY stage,model ORDER BY stage,model""",(month,))
    for row in rows:
        rate = rates.get(row['model'])
        row['cost'] = None
        if rate and (not (rate['input'] or rate['output']) or row['missing']<row['calls']):
            cost = (row['tokens_in']*rate['input']+row['tokens_out']*rate['output'])/1e6
            row['cost'] = round(cost+row['seconds']*rate['minute']/60,6)
    return rows


def install(app,store,admin):
    @app.get('/api/admin/usage',dependencies=[Depends(admin)])
    def view():
        return {'rows':totals(store),'rates':list(read(store,'rates',{}).values())}

    @app.put('/api/admin/usage',dependencies=[Depends(admin)])
    def save(body: Rate):
        rates = read(store,'rates',{})
        rates[body.model] = body.model_dump()
        write(store,'rates',rates)
        return {'ok':True}
