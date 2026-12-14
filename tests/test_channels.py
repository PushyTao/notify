from fastapi.testclient import TestClient
from app.main import create_app
from app.channels import notify

def test_optional_webhooks_recover_independently(tmp_path):
    app=create_app(tmp_path/'db','x'*40,'my-test-password')
    db=app.state.store
    with TestClient(app) as client:
        path='/api/admin/channels'
        assert client.get(path).status_code==401
        token=client.post('/api/login',json={'password':'my-test-password'}).json()['csrf']
        client.headers['X-CSRF-Token']=token
        hooks={'wechat':'https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=private-token',
               'feishu':'https://open.feishu.cn/open-apis/bot/v2/hook/another-token'}
        assert client.put(path,json={'wechat':'https://other.invalid/?secret'}).status_code==422
        assert client.put(path,json=hooks).is_success
        assert 'private-token' not in str(db.all('SELECT * FROM monitor_state'))
        assert 'token' not in client.get(path).text
        calls=[]
        def sender(name,url,message):
            assert url==hooks[name]
            calls.append((name,message))
            if name=='wechat' and len(calls)<3:
                raise ValueError('private-token')
        for now in [1000,1010,1400]:
            notify(db,app.state.settings,{'queue':'任务积压'},now,sender)
        assert len(calls)==3
        notify(db,app.state.settings,{},1500,sender)
        assert len(calls)==5 and '恢复' in calls[-1][1]
        assert client.put(path,json={'clear':['feishu']}).is_success
        assert client.get(path).json()['wechat'] and not client.get(path).json()['feishu']
