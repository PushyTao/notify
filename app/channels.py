"""Independent administrator alerts. Only accept known bot endpoints."""
from typing import Literal

import httpx
from fastapi import Depends
from pydantic import Field

from app.monitor import read, write
from app.schemas import StrictModel

NAMES = {'wechat':'企业微信','feishu':'飞书'}


class Channels(StrictModel):
    wechat: str = Field(default='',pattern=r'^(?:https://qyapi\.weixin\.qq\.com/cgi-bin/webhook/send\?key=[a-zA-Z0-9_-]{8,128})?$')
    feishu: str = Field(default='',pattern=r'^(?:https://open\.feishu\.cn/open-apis/bot/v2/hook/[a-zA-Z0-9_-]{8,128})?$')
    clear: list[Literal['wechat','feishu']] = Field(default_factory=list)


def install(app,store,settings,admin):
    @app.get('/api/admin/channels',dependencies=[Depends(admin)])
    def view():
        saved = read(store,'channels',{})
        return {k:bool(saved.get(k)) for k in NAMES}

    @app.put('/api/admin/channels',dependencies=[Depends(admin)])
    def save(body:Channels):
        saved = read(store,'channels',{})
        for name in NAMES:
            if name in body.clear:
                saved.pop(name,None)
            elif getattr(body,name):
                saved[name] = settings.encrypt(getattr(body,name))
        write(store,'channels',saved)
        return {'ok':True}


def send(name,url,message):
    if name=='wechat':
        payload = {'msgtype':'text','text':{'content':message}}
        key = 'errcode'
    else:
        payload = {'msg_type':'text','content':{'text':message}}
        key = 'code'
    response = httpx.post(url,json=payload,timeout=5,trust_env=False,follow_redirects=False)
    response.raise_for_status()
    if response.json().get(key) != 0:
        raise ValueError('机器人拒绝消息')


def notify(store,settings,issues,now,sender=send):
    saved = read(store,'channels',{})
    for name in NAMES:
        if not saved.get(name):
            continue
        key = 'sent_'+name
        state = read(store,key,{})
        if state.get('target') != saved[name]:
            state = {'target':saved[name]}
        old = state.get('issues',{})
        new, gone = issues.keys()-old.keys(), old.keys()-issues.keys()
        if not (new or gone):
            if state.pop('failure',0):
                write(store,key,state)
            continue
        if state.get('failure',0) and now-state['failure']<300:
            continue
        lines = ['长虹 · 运行异常' if new else '长虹 · 服务恢复']
        lines.extend('异常 · '+issues[k] for k in sorted(new))
        lines.extend('已恢复 · 原告警为 '+old[k] for k in sorted(gone))
        try:
            url = settings.decrypt(saved[name])
            Channels(**{name:url})
            sender(name,url,'\n'.join(lines)[:640])
        except Exception:
            state['failure'] = now
        else:
            state.update(issues=issues,failure=0)
        write(store,key,state)


def failures(store):
    saved = read(store,'channels',{})
    failed = []
    for name,label in NAMES.items():
        if saved.get(name):
            state = read(store,'sent_'+name,{})
            if state.get('target')==saved[name] and state.get('failure'):
                failed.append(label)
    return failed
