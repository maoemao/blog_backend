import json
import pytest
from app import db
from app.models.article import Article
from app.models.chat_usage import ChatUsage
from app.routes import chat as chat_routes


def _parse_sse_events(raw_bytes):
    text = raw_bytes.decode('utf-8')
    events = []
    for block in text.split('\n\n'):
        block = block.strip()
        if not block:
            continue
        for line in block.splitlines():
            if line.startswith('data:'):
                events.append(json.loads(line[5:].strip()))
    return events


def test_chat_requires_auth(client):
    resp_quota = client.get('/api/chat/quota')
    assert resp_quota.status_code == 401

    resp_chat = client.post('/api/chat', json={'message': '你好'})
    assert resp_chat.status_code == 401


def test_chat_quota_endpoint(client, auth_headers, app):
    app.config['GEMINI_API_KEY'] = 'test-key'
    app.config['CHAT_DAILY_LIMIT'] = 50

    resp = client.get('/api/chat/quota', headers=auth_headers)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['limit'] == 50
    assert data['used'] == 0
    assert data['remaining'] == 50
    assert data['configured'] is True


from app.models.user import User


def test_chat_agui_sse_stream_and_blog_rag(client, auth_headers, app, monkeypatch):
    app.config['GEMINI_API_KEY'] = 'test-key'
    app.config['CHAT_DAILY_LIMIT'] = 50

    user = User.query.first()
    # 插入一篇博客文章供站内检索工具命中
    art = Article(
        title='Nginx SSE 调优实战',
        content='在 Nginx 中配置 proxy_buffering off 可以让 SSE 流式输出不卡顿。',
        author_id=user.id,
    )
    db.session.add(art)
    db.session.commit()

    def fake_stream_gemini(api_key, model, payload):
        assert api_key == 'test-key'
        assert 'Nginx SSE 调优实战' in payload['systemInstruction']['parts'][0]['text']
        yield '关闭 '
        yield 'proxy_buffering 即可。'

    monkeypatch.setattr(chat_routes, 'stream_gemini_sse', fake_stream_gemini)

    resp = client.post(
        '/api/chat',
        headers=auth_headers,
        json={'message': 'Nginx 如何配置 SSE？', 'use_blog_context': True},
    )
    assert resp.status_code == 200
    assert resp.mimetype == 'text/event-stream'
    assert resp.headers.get('X-Accel-Buffering') == 'no'

    events = _parse_sse_events(resp.data)
    types = [e['type'] for e in events]

    assert types[0] == 'RUN_STARTED'
    assert 'STATE_SNAPSHOT' in types
    assert 'TOOL_CALL_START' in types
    assert 'TOOL_CALL_RESULT' in types
    assert 'TEXT_MESSAGE_START' in types
    assert 'TEXT_MESSAGE_CONTENT' in types
    assert 'TEXT_MESSAGE_END' in types
    assert types[-1] == 'RUN_FINISHED'

    content = ''.join(e['delta'] for e in events if e['type'] == 'TEXT_MESSAGE_CONTENT')
    assert content == '关闭 proxy_buffering 即可。'

    snapshot = next(e['snapshot'] for e in events if e['type'] == 'STATE_SNAPSHOT')
    assert snapshot['quota']['used'] == 1
    assert snapshot['quota']['remaining'] == 49


def test_chat_daily_limit_50_enforced(client, auth_headers, app):
    app.config['GEMINI_API_KEY'] = 'test-key'
    app.config['CHAT_DAILY_LIMIT'] = 50

    user = User.query.first()
    # 模拟今天已经用了 50 次
    usage = ChatUsage(user_id=user.id, usage_date=chat_routes._today_str(), count=50)
    db.session.add(usage)
    db.session.commit()

    resp = client.post('/api/chat', headers=auth_headers, json={'message': '第 51 次请求'})
    assert resp.status_code == 429
    data = resp.get_json()
    assert data['quota']['used'] == 50
    assert data['quota']['remaining'] == 0
