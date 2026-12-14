"""Read-only Docker Hub version reminder, opt-in and rate limited."""
import os
import re

from fastapi import Depends
import httpx

from app.monitor import read,write
from app.schemas import StrictModel


def tags():
    response = httpx.get('https://hub.docker.com/v2/namespaces/pushytao/repositories/notify/tags',
                         params={'page_size':100},timeout=5,trust_env=False)
    response.raise_for_status()
    return [item['name'] for item in response.json()['results']]


def version(name):
    if re.fullmatch(r'[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}',name):
        return tuple(map(int,name.split('.')))
    return ()


def check(store,now,fetch=tags):
    current = os.getenv('APP_VERSION','dev')
    result = {'current':current,'enabled':bool(read(store,'version_check'))}
    if not result['enabled']:
        return result
    cached = read(store,'hub_tags',{})
    if not cached or now-cached['at'] >= (3600 if cached.get('error') else 86400):
        try:
            latest = max((name for name in fetch() if version(name)),key=version)
            cached = {'at':now,'latest':latest}
        except Exception:
            cached = {'at':now,'error':True}
        write(store,'hub_tags',cached)
    result.update(cached)
    result['update'] = bool(version(current) and version(cached.get('latest',''))>version(current))
    return result


class Config(StrictModel):
    enabled: bool


def install(app,store,admin):
    @app.get('/api/admin/version',dependencies=[Depends(admin)])
    def view():
        return {'current':os.getenv('APP_VERSION','dev'),'enabled':bool(read(store,'version_check'))}

    @app.put('/api/admin/version',dependencies=[Depends(admin)])
    def update(body:Config):
        write(store,'version_check',body.enabled)
        return {'ok':True}
