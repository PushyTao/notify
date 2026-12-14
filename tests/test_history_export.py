import csv
import io

import pytest
from fastapi.testclient import TestClient

from app.main import create_app


PATH = '/api/admin/history/export'


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / 'export.db', 'x' * 40, 'strong-password', False)
    with app.state.store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('甲','a',1),('乙','b',1)")
        for index, (author, published, status) in enumerate([
            (1, 1704038399, 'complete'), (1, 1704038400, 'complete'), (1, 1704124799, 'complete'),
            (1, 1704124800, 'complete'), (2, 1704038400, 'complete'), (1, 1704038400, 'pending')
        ]):
            db.execute("""INSERT INTO videos(video_id,author_id,author_name,published_at,status,title,summary,
                          transcript,url,media_url) VALUES(?,?,'+作者',?,?,?,? ,?,'https://example.com','signed-secret')""",
                       (str(index), author, published, status, '-标题', '  @SUM(1)', '=1+2\n中文,"全文"'))
    with TestClient(app) as c:
        yield c


def login(c):
    c.post('/api/login', json={'password': 'strong-password'})


def test_export_is_admin_only_and_preserves_csv_order_and_text(client):
    assert client.get(PATH).status_code == 401
    login(client)
    response = client.get(PATH, params={'author_id': '1', 'start': '2024-01-01', 'end': '2024-01-01'})
    assert response.status_code == 200 and 'attachment' in response.headers['content-disposition']
    assert response.content.startswith(b'\xef\xbb\xbf')
    rows = list(csv.reader(io.StringIO(response.content.decode('utf-8-sig'))))
    assert rows[0] == ['更新时间', '博主名称', '总结内容', '内容全文', '原视频标题', '原视频链接']
    assert [row[0] for row in rows[1:]] == ['2024-01-01 23:59:59', '2024-01-01 00:00:00']
    assert rows[1][1:] == ["'+作者", "'  @SUM(1)", "'=1+2\n中文,\"全文\"", "'-标题", 'https://example.com']
    assert 'signed-secret' not in response.text


def test_export_json_keeps_raw_transcript_excludes_pending_and_credentials(client):
    login(client)
    response = client.get(PATH, params={'format': 'json', 'author_id': '', 'start': '', 'end': ''})
    assert response.status_code == 200
    assert 'signed-secret' not in response.text
    assert [row['video_id'] for row in response.json()] == ['3', '2', '4', '1', '0']
    assert response.json()[0]['transcript'] == '=1+2\n中文,"全文"'
    assert client.get(PATH, params={'format': 'json', 'start': '2025-01-01'}).json() == []
    assert client.get(PATH, params={'start': '2024-01-02', 'end': '2024-01-01'}).status_code == 422
    assert client.get(PATH, params={'author_id': '-1'}).status_code == 422


def test_export_handles_identical_timestamps_across_multiple_pages(client):
    login(client)
    with client.app.state.store.connect() as db:
        db.executemany("""INSERT INTO videos(video_id,author_id,author_name,published_at,status,title,summary,
                          transcript,url,media_url) VALUES(?,1,'甲',1704038400,'complete','题','摘',?,
                          'https://example.org','signed-secret')""", [(str(i), str(i)) for i in range(6, 206)])
    records = client.get(PATH, params={'format': 'json'}).json()
    assert len(records) == len({row['video_id'] for row in records}) == 205
    table = client.get(PATH).content.decode('utf-8-sig')
    assert [row[3] for row in list(csv.reader(io.StringIO(table)))[1:] if row[3].isdigit()] == [
        str(i) for i in range(205, 5, -1)]
