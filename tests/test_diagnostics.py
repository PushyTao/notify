from app.security import safe_error, task_error
from app.integrations import IntegrationError,DtkTaskPending


def test_known_errors_are_actionable_but_unknown_values_are_private():
    assert '启用总结模型' in safe_error(ValueError('请先启用总结模型'))
    assert '限流' in safe_error(IntegrationError('模型返回 HTTP 429'))
    assert '队列' in safe_error(DtkTaskPending('DTK 采集任务等待超时'))
    msg = task_error('videos',ValueError('token=secret'),1700000000)
    assert 'secret' not in msg and '视频' in msg and '2023-11-15' in msg
