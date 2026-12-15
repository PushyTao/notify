import httpx
import pytest
import wave

from app import integrations as media
from app.schemas import validate_settings


def serve(monkeypatch, length, body=b'video'):
    client = httpx.Client
    def handler(request):
        headers = {} if length is None else {'Content-Length': str(length)}
        return httpx.Response(200, headers=headers, stream=httpx.ByteStream(body))
    monkeypatch.setattr(media, '_public_ip', lambda *args: '8.8.8.8')
    monkeypatch.setattr(httpx, 'Client', lambda **kw: client(transport=httpx.MockTransport(handler), **kw))


def test_default_allows_large_video_header_and_more_than_90_seconds(monkeypatch, tmp_path):
    serve(monkeypatch, 180 * 1024**2, b'x' * (180 * 1024**2))
    times = iter([0, 1, 150])
    monkeypatch.setattr(media, 'monotonic', lambda: next(times))
    media._download_media('https://cdn.example/video', tmp_path/'file')
    assert (tmp_path/'file').stat().st_size == 180 * 1024**2


@pytest.mark.parametrize('length', [None, 2097152])
def test_limit_reports_observed_size_without_signed_url(monkeypatch, tmp_path, length):
    serve(monkeypatch, length, b'x' * 2097152)
    with pytest.raises(media.IntegrationError) as exc:
        media._download_media('https://cdn.example/?key=secret', tmp_path/'file', {'media_limit_mib': 1})
    assert '2.00 MiB' in str(exc.value) and '1 MiB' in str(exc.value) and 'secret' not in str(exc.value)
    assert ('至少' in str(exc.value)) == (length is None)
    assert not (tmp_path/'file').exists() or (tmp_path/'file').stat().st_size <= 1048576


def test_custom_download_timeout(monkeypatch, tmp_path):
    serve(monkeypatch, 5)
    times = iter([0, 1, 26])
    monkeypatch.setattr(media, 'monotonic', lambda: next(times))
    with pytest.raises(media.IntegrationError, match='25 秒'):
        media._download_media('https://cdn.example/v', tmp_path/'v', {'media_timeout_seconds': 25})


def test_download_settings_are_bounded_integers():
    validate_settings('asr', {'media_limit_mib': 512, 'media_timeout_seconds': 300})
    for name, value in [('media_limit_mib', 1025), ('media_limit_mib', True),
                        ('media_timeout_seconds', 0), ('media_timeout_seconds', 1801)]:
        with pytest.raises(ValueError):
            validate_settings('asr', {name: value})


def test_duration_limit_checks_audio_frames_and_settings(monkeypatch, tmp_path):
    wav = tmp_path/'audio.wav'
    with wave.open(str(wav), 'wb') as out:
        out.setparams((1, 2, 16000, 0, 'NONE', 'not compressed'))
        out.writeframes(b'\x00\x00' * (16000*60 + 1))
    commands = []
    def run(args, **kw):
        commands.append(args)
        return media.subprocess.CompletedProcess(args, 0)
    monkeypatch.setattr(media.subprocess, 'run', run)
    media._extract_audio('input', wav)
    assert commands[0][commands[0].index('-t')+1] == '3601'
    with pytest.raises(media.IntegrationError, match='1 分钟'):
        media._extract_audio('input', wav, {'audio_limit_minutes': 1})
    validate_settings('asr', {'audio_limit_minutes': 60})
    for invalid in (0, False, 121, '30'):
        with pytest.raises(ValueError):
            validate_settings('asr', {'audio_limit_minutes': invalid})
