"""模型故障切换。保留主配置，按管理员明确选择的顺序调用备用服务。"""
import time
from typing import Literal
from contextlib import nullcontext
import json

from fastapi import Depends, HTTPException
from pydantic import Field, StrictBool

from app.db import assert_owner
from app.schemas import StrictModel
from app.security import safe_error


def init_db(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS summary_backups (
            model INTEGER PRIMARY KEY REFERENCES models(id) ON DELETE CASCADE,
            priority INTEGER NOT NULL UNIQUE, enabled INTEGER NOT NULL
        );
        CREATE TRIGGER IF NOT EXISTS reset_backup AFTER UPDATE OF base_url,model_id,enabled ON models
        WHEN NEW.base_url != OLD.base_url OR NEW.model_id != OLD.model_id OR NEW.enabled=1
        BEGIN
            DELETE FROM summary_backups WHERE model=NEW.id;
        END;
        CREATE TABLE IF NOT EXISTS model_attempts (
            id INTEGER PRIMARY KEY, video_id INTEGER NOT NULL REFERENCES videos(id) ON DELETE CASCADE,
            stage TEXT NOT NULL, model_name TEXT NOT NULL, model_id TEXT NOT NULL,
            fallback INTEGER NOT NULL, success INTEGER NOT NULL, error TEXT NOT NULL, created_at REAL NOT NULL
        );
        CREATE TABLE IF NOT EXISTS whisper_backup (
            id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL, model TEXT NOT NULL
        );
    """)
    db.execute('BEGIN IMMEDIATE')
    if 'requests' not in {r[1] for r in db.execute('PRAGMA table_info(model_attempts)')}:
        db.execute("ALTER TABLE model_attempts ADD COLUMN requests TEXT NOT NULL DEFAULT '[]'")
    db.commit()


class Destination(StrictModel):
    id: int = Field(gt=0, le=2**63-1)
    base_url: str
    model_id: str


class SummaryPolicy(StrictModel):
    enabled: StrictBool
    models: list[Destination]


class WhisperPolicy(StrictModel):
    enabled: StrictBool
    model: Literal['tiny', 'base', 'small', 'medium', 'large-v3']


def _whisper_policy(store):
    row = store.one('SELECT enabled,model FROM whisper_backup WHERE id=1')
    return {'enabled': bool(row and row['enabled']), 'model': row['model'] if row else 'small'}


def install(app, store, settings, admin):
    @app.get('/api/admin/failover', dependencies=[Depends(admin)])
    def view():
        rows = store.all('SELECT model,enabled FROM summary_backups ORDER BY priority')
        attempts = store.all('SELECT * FROM model_attempts ORDER BY id DESC LIMIT 50')
        for attempt in attempts:
            attempt['requests'] = json.loads(attempt['requests'])
        return {
            'summary': {'enabled': any(r['enabled'] for r in rows), 'model_ids': [r['model'] for r in rows]},
            'whisper': _whisper_policy(store),
            'attempts': attempts,
        }

    @app.put('/api/admin/failover/summary', dependencies=[Depends(admin)])
    def save_summary(body: SummaryPolicy):
        if body.enabled and not body.models:
            raise HTTPException(422, '请至少选择一个备用模型')
        if len(set(m.id for m in body.models)) != len(body.models):
            raise HTTPException(422, '请勿重复配置同一个备用模型')
        with store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if body.enabled and not db.execute('SELECT 1 FROM models WHERE enabled=1').fetchone():
                raise HTTPException(422, '请先启用主模型')
            db.execute('DELETE FROM summary_backups')
            for priority, dest in enumerate(body.models, 1):
                found = db.execute('SELECT 1 FROM models WHERE id=? AND enabled=0 AND base_url=? AND model_id=?',
                                   (dest.id, dest.base_url, dest.model_id)).fetchone()
                if not found:
                    raise HTTPException(422, '备用模型不能是主模型，请刷新后核对配置')
                db.execute('INSERT INTO summary_backups(model,priority,enabled) VALUES(?,?,?)',
                           (dest.id, priority, body.enabled))
        return {'ok': True}


    @app.put('/api/admin/failover/whisper', dependencies=[Depends(admin)])
    def save_whisper(body: WhisperPolicy):
        with store.connect() as db:
            db.execute('INSERT OR REPLACE INTO whisper_backup(id,enabled,model) VALUES(1,?,?)',
                       (body.enabled, body.model))
        return {'ok': True}


def _attempt(store, video, stage, name, model_id, fallback, call):
    with store.connect() as db:
        assert_owner(db, 'videos', video)
    from app.usage import metering
    with metering(store,stage) as requests:
        try:
            result = call()
            if not result or not result.strip():
                raise ValueError('模型未返回总结' if stage == 'summary' else '没有可识别的语音')
            error = None
        except Exception as exc:
            result, error = None, exc
    with store.connect() as db:
        db.execute("""INSERT INTO model_attempts(video_id,stage,model_name,model_id,fallback,success,error,created_at,requests)
                      VALUES(?,?,?,?,?,?,?,?,?)""",
                   (video['id'], stage, name, model_id, fallback, error is None,
                    safe_error(error) if error is not None else '', time.time(), json.dumps(requests)))
    return result, error


def summarize(store, settings, video, integrations, transcript, prompt):
    primary = store.one('SELECT * FROM models WHERE enabled=1')
    if not primary:
        raise ValueError('请先启用总结模型')
    backups = store.all("""SELECT m.id,m.base_url,m.model_id FROM summary_backups b JOIN models m ON m.id=b.model
                           WHERE b.enabled=1 AND m.enabled=0 ORDER BY b.priority""")
    for index, candidate in enumerate([primary, *backups]):
        model = primary
        if index:
            # 上一个请求可能耗时较长。切换前重新确认备用模型仍获授权。
            model = store.one("""SELECT m.* FROM summary_backups b JOIN models m ON m.id=b.model
                                 WHERE b.enabled=1 AND m.enabled=0 AND m.id=? AND m.base_url=? AND m.model_id=?""",
                              (candidate['id'], candidate['base_url'], candidate['model_id']))
            if not model:
                continue
        model['api_key'] = settings.decrypt(model['api_key'])
        result, error = _attempt(store, video, 'summary', model['name'], model['model_id'], index > 0,
                                 lambda: integrations.summarize(transcript, model, prompt))
        if error is None:
            return result, model['model_id']
    raise error


class MimoSegments:
    """部分转写只用于同一任务续传，全文落库或取消时由数据库同步清理。"""

    def __init__(self, store, settings, video):
        self.store, self.settings, self.video = store, settings, video

    def get(self, position, fingerprint):
        row = self.store.one('''SELECT content FROM mimo_segments
                                WHERE video_id=? AND position=? AND fingerprint=?''',
                             (self.video['id'], position, fingerprint))
        return self.settings.decrypt(row['content']) if row else None

    def save(self, position, fingerprint, text):
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            assert_owner(db, 'videos', self.video)
            db.execute('''INSERT OR REPLACE INTO mimo_segments(video_id,position,fingerprint,content)
                          VALUES(?,?,?,?)''',
                       (self.video['id'], position, fingerprint, self.settings.encrypt(text)))


def transcribe(store, settings, video, integrations, media_url, *, alternate=None, run_stage=None):
    cfg = settings.get('asr')
    backend = cfg.get('backend') or 'local'
    if backend == 'mimo':
        cfg = {**cfg, '_segments': MimoSegments(store, settings, video)}
    default = {'local': 'small', 'mimo': 'mimo-v2.5-asr', 'api': 'whisper-1'}
    model = cfg['model'].strip() or default.get(backend, '')
    policy = _whisper_policy(store)
    # 先准备音频，换流和下载失败都不计作模型调用。
    prepare = getattr(integrations, 'prepared_audio', None)
    with (prepare(media_url, cfg, alternate=alternate, run_stage=run_stage) if prepare else nullcontext()) as wav:
        # 首次提取失败后可能在同一次任务中换流成功。
        video['_stage'] = 'asr'
        audio = {'audio_path': wav} if wav is not None else {}
        result, error = _attempt(store, video, 'asr', backend, model, False,
                                 lambda: integrations.transcribe(media_url, cfg, **audio))
        if error is not None and backend in ('api', 'mimo') and policy['enabled'] and _whisper_policy(store) == policy:
            language = cfg.get('language', '').strip()
            local = {'backend': 'local', 'model': policy['model'], 'cache_dir': cfg['cache_dir'],
                     'language': '' if language == 'auto' else language}
            result, error = _attempt(store, video, 'asr', 'local', local['model'], True,
                                     lambda: integrations.transcribe(media_url, local, **audio))
    if error is not None:
        raise error
    return result
