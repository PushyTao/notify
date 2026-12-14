"""DTK 队列与任务调度。"""
import hashlib
import json
import time


class DtkRequest:
    """按接口、身份和完整分页参数复用任务，无需保存凭据或作品内容。"""

    def __init__(self, store, endpoint, params):
        self.store = store
        self.key = hashlib.sha256(json.dumps([str(endpoint), params], sort_keys=True).encode()).hexdigest()
        self.started = time.time()
        self.task_id = None

    def acquire(self):
        if self.store is None:
            return True
        with self.store.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            # 首次请求最多等待 35 秒，进程中断后允许其他 worker 收回未取得 ID 的占位。
            db.execute('DELETE FROM dtk_requests WHERE task_id IS NULL AND started < ?', (self.started - 60,))
            row = db.execute('SELECT task_id,started FROM dtk_requests WHERE request_key=?', (self.key,)).fetchone()
            if row:
                self.task_id = row['task_id']
                self.started = row['started']
                return bool(self.task_id)
            db.execute('INSERT INTO dtk_requests(request_key,started) VALUES(?,?)', (self.key, self.started))
            return True

    def remember(self, task_id):
        self.task_id = task_id
        if self.store is not None:
            with self.store.connect() as db:
                db.execute('UPDATE dtk_requests SET task_id=? WHERE request_key=? AND started=?',
                           (task_id, self.key, self.started))

    def finish(self):
        if self.store is not None:
            with self.store.connect() as db:
                db.execute('DELETE FROM dtk_requests WHERE request_key=? AND started=? AND task_id IS ?',
                           (self.key, self.started, self.task_id))


def _backoff(db, author):
    if author.get('provider') != 'self_hosted':
        return 1
    metrics = dict(db.execute("""SELECT key,value FROM runtime WHERE key IN
                               ('dtk_queue_depth','dtk_queue_age','monitor_heartbeat')"""))
    if 'monitor_heartbeat' not in metrics or not 0 <= time.time()-metrics['monitor_heartbeat'] < 120:
        return 1
    depth = metrics.get('dtk_queue_depth', 0)
    age = metrics.get('dtk_queue_age', 0)
    if depth >= 20 or age >= 300:
        return 4
    if depth >= 5 or age >= 90:
        return 2
    return 1


def poll_interval(db, author):
    return min(86400, author['interval_seconds'] * _backoff(db, author))


def retry_delay(db, author, delay):
    return min(3600, delay * _backoff(db, author))
