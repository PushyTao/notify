from app.db import Store
from app.usage import metering,record,totals,Rate
from app import integrations
from app.monitor import write


def test_tokens_missing_usage_and_audio_charges(tmp_path,monkeypatch):
    store=Store(tmp_path/'db')
    write(store,'rates',{'model':Rate(model='model',input=10,output=20).model_dump(),
                         'voice':Rate(model='voice',minute=2).model_dump()})
    assert totals(store)==[]
    def request(*args,**kwargs):
        return 200,{'choices':[{'message':{'content':'ok'}}],
                    'usage':{'prompt_tokens':10000,'completion_tokens':1000}}
    monkeypatch.setattr(integrations,'_json_request',request)
    with metering(store,'summary'):
        integrations._completion({'model_id':'model','base_url':'https://example.com'},'prompt','text')
        record('model',{})
        record('other',{'usage':{'prompt_tokens':'invalid'}})
    with metering(store,'asr'):
        record('voice',{},seconds=90)
    record('outside',{})
    rows={r['model']:r for r in totals(store)}
    assert set(rows)=={'model','voice','other'}
    assert rows['model']['calls']==2 and rows['model']['missing']==1
    assert rows['model']['tokens_in']==10000 and rows['model']['cost']==0.12
    assert rows['voice']['cost']==3 and rows['other']['cost'] is None
