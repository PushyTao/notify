"""DTK 队列与任务调度。"""


def _backoff(db, author):
    if author.get('provider') != 'self_hosted':
        return 1
    metrics = dict(db.execute("SELECT key,value FROM runtime WHERE key IN ('dtk_queue_depth','dtk_queue_age')"))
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
