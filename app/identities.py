"""按管理员授权核验 DTK 登录身份，不保存 Cookie 或上游原始响应。"""
from copy import deepcopy
from datetime import datetime
import json
import time
from uuid import UUID

from fastapi import Depends, HTTPException
from pydantic import Field

from app import integrations
from app.monitor import read, write
from app.schemas import StrictModel


class Policy(StrictModel):
    enabled: bool = False
    auto_switch: bool = False
    backups: list[UUID] = Field(default_factory=list, max_length=5)


def _policy(store, collector):
    cfg = read(store, 'identity_policy', {})
    if cfg.get('base_url') != collector['base_url'] or cfg.get('primary') != collector['identity_id']:
        return {}
    return cfg


def _save_rows(store, cfg, rows):
    # 请求期间管理员可能已经撤销授权，不让旧检查覆盖新配置。
    with store.connect() as db:
        return db.execute("UPDATE monitor_state SET value=? WHERE key='identity_policy' AND value=?",
                          (json.dumps({**cfg, 'rows': rows}), json.dumps(cfg))).rowcount == 1


def _candidates(cfg, rows):
    primary = str(UUID(cfg['primary']))
    states = {r['id']: r for r in rows}
    ids = [primary]
    if not cfg.get('auto_switch'):
        return ids
    now = time.time()
    for identity in cfg['backups']:
        if states.get(identity, {}).get('status') == '正常':
            ids.append(identity)
    return [i for i in ids if states.get(i, {}).get('status') not in ('已过期', '已失效')
            and (states.get(i, {}).get('expires_at') is None or states[i]['expires_at'] > now)]


def collect(settings, params, fetch):
    store = settings.get('_store')
    if store is None or not params.get('identity') or settings.get('_probe'):
        return fetch(params)
    cfg = _policy(store, settings)
    if not cfg.get('enabled') or not cfg.get('auto_switch'):
        return fetch(params)
    rows = deepcopy(cfg.get('rows', []))
    for identity in _candidates(cfg, rows):
        if _policy(store, settings) != cfg:
            raise integrations.IntegrationError('身份配置已更改，请重新采集')
        try:
            return fetch({**params, 'identity': identity})
        except integrations.IntegrationError as exc:
            if exc.code != 'IDENTITY_LOGIN_REQUIRED':
                raise
            for row in rows:
                if row['id'] == identity:
                    row['status'] = '已失效'
            if not _save_rows(store, cfg, rows):
                raise
            cfg['rows'] = deepcopy(rows)
    raise integrations.IntegrationError('DTK 登录身份已失效，暂无验证通过的备用身份')


def install(app, store, settings, admin):
    @app.get('/api/admin/identities', dependencies=[Depends(admin)])
    def get_policy():
        cfg = _policy(store, settings.get('collector'))
        rows = cfg.get('rows', [])
        ids = _candidates(cfg, rows) if cfg.get('enabled') else []
        return {'enabled': bool(cfg.get('enabled')), 'rows': rows, 'active': ids[0] if ids else None,
                'auto_switch': bool(cfg.get('auto_switch')), 'backups': cfg.get('backups', [])}

    @app.put('/api/admin/identities', dependencies=[Depends(admin)])
    def save_policy(body: Policy):
        collector = settings.get('collector')
        if body.enabled:
            try:
                UUID(collector['identity_id'])
            except ValueError:
                raise HTTPException(422, '请先在视频采集配置中保存有效的主身份 UUID') from None
            if not collector['api_key'] or not collector['base_url']:
                raise HTTPException(422, '请先保存 DTK 地址和密钥')
        if body.auto_switch and (not body.enabled or not body.backups):
            raise HTTPException(422, '自动切换需要启用身份检查并配置备用身份')
        if len(set(body.backups)) != len(body.backups) or (body.enabled and UUID(collector['identity_id']) in body.backups):
            raise HTTPException(422, '主身份和备用身份不能重复')
        rows = []
        if body.enabled:
            rows = [{'id': str(UUID(collector['identity_id'])), 'label': '主身份'}]
            rows.extend({'id': str(identity), 'label': f'备用身份 {index}'}
                        for index, identity in enumerate(body.backups, 1))
        write(store, 'identity_policy', {**body.model_dump(mode='json'), 'base_url': collector['base_url'],
                                        'primary': collector['identity_id'], 'rows': rows})
        return {'ok': True}


def _timestamp(text):
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text)
        return moment.timestamp() if moment.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def _check(store, collector, cfg, row, now):
    row.update(checked_at=now, next_check=now + 21600)
    try:
        info = integrations.identity_profile(collector, row['id'])
        if not info:
            row['status'] = '未找到身份'
            return
        row.update(expires_at=_timestamp(info.get('expires_at')), last_used_at=_timestamp(info.get('last_used_at')))
        if row['expires_at'] is not None and row['expires_at'] <= now:
            row['status'] = '已过期'
        elif info.get('state') == 'retired' or info.get('authenticated') is False:
            row['status'] = '已失效'
        elif info.get('state') not in ('active', 'degraded') or info.get('authenticated') is not True:
            row['status'] = '暂不可用'
        else:
            author = store.one("SELECT source_id FROM authors WHERE enabled AND provider='self_hosted' ORDER BY id LIMIT 1")
            if not author:
                row['status'] = '未验证（无启用的自部署博主）'
                return
            if _policy(store, collector) != cfg:
                return
            integrations.check_identity({**collector, '_store': store, '_probe': True}, row['id'], author['source_id'])
            row['status'] = '正常'
    except integrations.DtkTaskPending:
        row.update(status='验证中', next_check=now+30)
    except integrations.IntegrationError as exc:
        row['status'] = '已失效' if exc.code == 'IDENTITY_LOGIN_REQUIRED' else '验证失败'


def sample(store, settings, now):
    collector = settings.get('collector')
    cfg = _policy(store, collector)
    if not cfg.get('enabled'):
        return {}, {}
    rows = deepcopy(cfg.get('rows', []))
    issues = {}
    for row in sorted(rows, key=lambda r: r.get('next_check', 0)):
        if row.get('next_check', 0) <= now:
            _check(store, collector, cfg, row, now)
            break
    for row in rows:
        prefix = 'identity.' + row['id']
        expires = row.get('expires_at')
        if expires is not None:
            for days in (7, 3, 1):
                if expires - now <= days * 86400:
                    issues[f'{prefix}.{days}'] = f"抖音{row['label']} Cookie 距到期不足或等于 {days} 天"
            if expires <= now:
                row['status'] = '已过期'
        if row.get('status') in ('已过期', '已失效', '验证失败', '未找到身份', '暂不可用'):
            issues[prefix] = f"抖音{row['label']}{row['status']}，请检查 DTK 身份"
    if _policy(store, settings.get('collector')) != cfg:
        return {}, {}
    if rows != cfg.get('rows') and not _save_rows(store, cfg, rows):
        return {}, {}
    return {'rows': rows}, issues
