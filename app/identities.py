"""按管理员授权核验 DTK 登录身份，不保存 Cookie 或上游原始响应。"""
from datetime import datetime
from uuid import UUID

from fastapi import Depends, HTTPException

from app import integrations
from app.monitor import read, write
from app.schemas import StrictModel


class Policy(StrictModel):
    enabled: bool = False


def _policy(store, collector):
    cfg = read(store, 'identity_policy', {})
    if cfg.get('base_url') != collector['base_url'] or cfg.get('primary') != collector['identity_id']:
        return {}
    return cfg


def install(app, store, settings, admin):
    @app.get('/api/admin/identities', dependencies=[Depends(admin)])
    def get_policy():
        cfg = _policy(store, settings.get('collector'))
        return {'enabled': bool(cfg.get('enabled')), 'rows': read(store, 'identity_rows', []) if cfg else []}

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
        write(store, 'identity_rows', [])
        write(store, 'identity_policy', {**body.model_dump(), 'base_url': collector['base_url'],
                                        'primary': collector['identity_id']})
        return {'ok': True}


def _timestamp(text):
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text)
        return moment.timestamp() if moment.tzinfo else None
    except (ValueError, OverflowError, OSError):
        return None


def _check(store, collector, row, now):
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
            integrations.check_identity({**collector, '_store': store}, row['id'], author['source_id'])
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
    rows = read(store, 'identity_rows', []) or [{'id': str(UUID(cfg['primary'])), 'label': '主身份'}]
    issues = {}
    for row in rows:
        if row.get('next_check', 0) <= now:
            _check(store, collector, row, now)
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
    write(store, 'identity_rows', rows)
    return {'rows': rows}, issues
