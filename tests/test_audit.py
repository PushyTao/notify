from fastapi.testclient import TestClient
from app.main import create_app


def test_only_safe_audit_metadata(tmp_path):
    with TestClient(create_app(tmp_path/'db','x'*40,'my-test-password')) as client:
        assert client.get('/api/admin/audit').status_code==401
        token=client.post('/api/login',json={'password':'my-test-password'}).json()['csrf']
        result=client.post('/api/admin/models?private=test-secret',headers={'X-CSRF-Token':token},
            json={'name':'test','model_id':'test','base_url':'https://example.org','api_key':'private-key'})
        assert result.status_code==200
        records=client.get('/api/admin/audit').json()
        assert records[0]['route']=='/api/admin/models'
        assert records[1]['route']=='/api/login'
        assert all(x not in str(records) for x in ['test-secret','private-key',token,'my-test-password'])
