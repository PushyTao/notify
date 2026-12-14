from urllib.parse import parse_qs, urlsplit

from bs4 import BeautifulSoup
from fastapi.testclient import TestClient
import pytest

from app.main import create_app


@pytest.fixture
def client(tmp_path):
    app = create_app(tmp_path / 'notify.db', 'k'*40, 'test-password', False)
    with app.state.store.connect() as db:
        db.execute("INSERT INTO authors(name,source_id,created_at) VALUES('甲','u1',1),('乙','u2',1)")
        db.execute("""CREATE TABLE IF NOT EXISTS research_opinions(
                   video_id INTEGER PRIMARY KEY, sector TEXT, stance TEXT)""")
        db.executemany("""INSERT INTO videos
            (video_id,author_id,author_name,published_at,title,summary,transcript,status,url,media_url)
            VALUES(?,?,?,?,?,?,?,?, 'https://www.example.org','media')""", [
            ('a', 1, '甲', 1704038400, '市场盘点 50%_A', '板块升温', '600001 转强', 'complete'),
            ('b', 2, '乙', 1704124799, '行业分析', '下跌', '市场盘点 16000012', 'complete'),
            ('c', 1, '甲', 1704124800, '隔日收评', '市场盘点', '成交额', 'complete'),
            ('d', 1, '甲', 1704038401, '市场盘点 未公开', '600001', '升温', 'pending'),
        ])
        db.executemany('INSERT INTO research_opinions(video_id,sector,stance) VALUES(?,?,?)',
                       [(1,'银行','偏多'), (2,'证券','观望')])
    with TestClient(app) as c:
        yield c


def titles(client, params):
    res = client.get('/', params=params)
    assert res.is_success
    return [link.text for link in BeautifulSoup(res.text, 'html.parser').select('article .detail-link')]


def test_search_fields_literals_and_calendar_boundaries(client):
    a, b, c = '市场盘点 50%_A', '行业分析', '隔日收评'
    for field, expected in [('title', [a]), ('summary', [c]), ('transcript', [b]), ('all', [c, b, a])]:
        assert titles(client, {'field': field, 'q': '市场盘点'}) == expected
    assert titles(client, {'field': 'code', 'q': '600001'}) == [a]
    assert titles(client, {'q': '%_a'}) == [a]
    assert titles(client, {'q': "' OR 1=1 --"}) == []
    assert titles(client, {'start': '2024-01-01', 'end': '2024-01-01'}) == [b, a]
    assert titles(client, {'sector': '银行', 'stance': '偏多', 'author_id': '1'}) == [a]
    assert titles(client, {'sector': '银行', 'stance': '观望'}) == []
    for bad in [{'field':'unknown'}, {'start':'2024-02-30'}, {'start':'2025-01-01','end':'2024-01-01'}]:
        assert client.get('/', params=bad).status_code == 422


def test_missing_analysis_and_paginated_filter_links(client):
    with client.app.state.store.connect() as db:
        db.execute('DROP TABLE research_opinions')
        db.executemany("""INSERT INTO videos(video_id,author_id,author_name,published_at,title,summary,status,url,media_url)
            VALUES(?,1,'甲',1704038400,?,'A&B <测试>','complete','https://www.example.org','media')""",
                       [(str(i), f'第{i}期') for i in range(11)])
    assert titles(client, {'stance':'偏多'}) == []
    filters = {'field': 'summary', 'q': 'A&B <测试>', 'author_id': '1', 'end': '2024-01-01'}
    soup = BeautifulSoup(client.get('/', params=filters).text, 'html.parser')
    assert soup.select_one('a[href="/insights"]').text == '观点复盘'
    assert soup.select_one('input[name="q"]')['value'] == filters['q']
    link = soup.select_one('nav[aria-label="分页"] a')['href']
    assert parse_qs(urlsplit(link).query) == {k: [v] for k,v in {**filters, 'page':'2'}.items()}
    assert titles(client, {**filters, 'page':'2'}) == ['第0期']
