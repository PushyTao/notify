"""Deduplicated status changes, sent independently of the delivery worker."""
import smtplib
import ssl
from email.message import EmailMessage

from fastapi import Depends
from pydantic import model_validator

from app.monitor import read, write
from app.schemas import EmailInput, StrictModel


class Alerts(StrictModel):
    enabled: bool = False
    email: str = ''

    @model_validator(mode='after')
    def valid_address(self):
        if self.enabled or self.email:
            self.email=EmailInput(email=self.email).email
        return self


def install(app, store, admin):
    @app.get('/api/admin/alerts', dependencies=[Depends(admin)])
    def get_alerts():
        return read(store,'alerts',Alerts().model_dump())

    @app.put('/api/admin/alerts', dependencies=[Depends(admin)])
    def set_alerts(body: Alerts):
        write(store,'alerts',body.model_dump())
        return {'ok':True}


def problems(store,now):
    result={}
    for key,label,success in [('asr','语音转写','completed'),('summary','AI 总结','completed'),('mail','邮件投递','sent')]:
        events=store.all("""SELECT kind FROM activity WHERE kind IN (?,?) AND at>=?
                            ORDER BY id DESC LIMIT 3""",(key+'_error',success,now-86400))
        if len(events)==3 and all(e['kind']!=success for e in events):
            result[key]=label+'连续失败，请查看后台任务'
    return result


def send(recipient,subject,text,smtp,html=None):
    msg=EmailMessage()
    msg['To'],msg['From'],msg['Subject']=recipient,smtp['from_email'],subject
    msg.set_content(text)
    if html:
        msg.add_alternative(html,subtype='html')
    if not smtp['host'] or not smtp['from_email']:
        raise ValueError('未配置 SMTP')
    context=ssl.create_default_context()
    secure=smtp['tls']=='ssl'
    transport=smtplib.SMTP_SSL if secure else smtplib.SMTP
    with transport(smtp['host'],smtp['port'],timeout=15,**({'context':context} if secure else {})) as client:
        if smtp['tls']=='starttls':
            client.starttls(context=context)
        if smtp['username']:
            client.login(smtp['username'],smtp['password'])
        client.send_message(msg)


def dispatch(store,settings,issues,now,sender=send):
    cfg=read(store,'alerts',{})
    if not cfg.get('enabled'):
        return
    state=read(store,'notified',{})
    old=state.get('issues',{}) if state.get('email')==cfg['email'] else {}
    new=issues.keys()-old.keys()
    gone=old.keys()-issues.keys()
    if not (new or gone):
        if read(store,'alert_failure'):
            write(store,'alert_failure',0)
        return
    if now-(read(store,'alert_failure') or -1000)<300:
        return
    title='运行异常' if new else '服务恢复'
    lines=['异常 · '+issues[k] for k in sorted(new)]
    lines+=['已恢复 · 原告警为 '+old[k] for k in sorted(gone)]
    if gone and issues:
        lines+=['仍需检查 · '+issues[k] for k in sorted(issues.keys()-new)]
    try:
        sender(cfg['email'],'长虹 · '+title,'\n'.join(lines),settings.get('smtp'))
    except Exception:
        write(store,'alert_failure',now)
        return
    write(store,'alert_failure',0)
    write(store,'notified',{'email':cfg['email'],'issues':issues,'at':now})
