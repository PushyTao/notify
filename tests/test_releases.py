from app.db import Store
from app.monitor import write
from app.releases import check

def test_version_order_and_throttle(tmp_path,monkeypatch):
    store=Store(tmp_path/'v.db')
    monkeypatch.setenv('APP_VERSION','0.1.9')
    requests=[]
    def tags():
        requests.append(True)
        return ['latest','sha-ff','0.1.10','0.1.9','0.1.11-dev']
    assert check(store,100,tags)['current']=='0.1.9'
    assert not requests
    write(store,'version_check',True)
    result=check(store,100,tags)
    assert result['update'] and result['latest']=='0.1.10'
    assert check(store,200,tags)==result and len(requests)==1
