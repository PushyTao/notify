import hashlib
import hmac
import secrets
from datetime import datetime
from zoneinfo import ZoneInfo


def hash_password(password):
    salt = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 600_000).hex()
    return f'pbkdf2_sha256${salt}${digest}'


def verify_password(password, encoded):
    try:
        scheme, salt, expected = encoded.split('$')
        if scheme != 'pbkdf2_sha256':
            return False
        actual = hashlib.pbkdf2_hmac('sha256', password.encode(), salt.encode(), 600_000).hex()
        return hmac.compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False


def token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


STAGES = {'collect': '视频采集', 'download': '媒体下载', 'extract': '音频提取',
          'asr': '语音转写', 'summary': 'AI 总结', 'mail': '邮件投递'}


def task_error(table, error, now, stage=None):
    step = STAGES.get(stage) or {'authors':'博主采集', 'videos':'视频处理', 'deliveries':'邮件投递'}[table]
    at = datetime.fromtimestamp(now, ZoneInfo('Asia/Shanghai'))
    return f'{at:%Y-%m-%d %H:%M:%S} · {step} · {safe_error(error)}'


def safe_error(error):
    # Never store arbitrary provider messages or HTTP URLs: they may contain credentials.
    from httpx import HTTPStatusError, RequestError
    from app.integrations import DtkTaskPending, IntegrationError

    if type(error) is DtkTaskPending:
        return str(error)+'，请检查 DTK 队列和采集进程，稍后将继续查询'
    if type(error) is IntegrationError:
        message = str(error)
        for code, hint in [(401,'请核对密钥'), (403,'请核对接口权限'), (402,'请检查余额和配额'),
                           (429,'服务限流，请检查调用频率和配额'), (503,'服务暂不可用，请稍后重试')]:
            if message.endswith(f'HTTP {code}'):
                return message+'，'+hint
        return message
    if isinstance(error, HTTPStatusError):
        return f'上游服务返回 HTTP {error.response.status_code}，请检查凭据及服务状态'
    if isinstance(error, RequestError):
        return '网络连接失败或超时，请检查服务地址及网络'
    if isinstance(error, ValueError):
        if str(error) in {'请先启用总结模型','模型未返回总结','没有可识别的语音','记录尚未完成',
                          '采集接口必须返回列表','视频数据不完整'}:
            return str(error)
        return '数据或配置无效，请检查采集结果、转写内容和服务配置'
    return f'处理失败（{type(error).__name__}），请检查服务配置后重试'
