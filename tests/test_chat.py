import json
from app import db
from app.agent.types import AssistantReply, ToolCall
from app.models.article import Article
from app.models.chat_usage import ChatUsage
from app.models.user import User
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
    assert data['memory'] is None


def test_chat_agent_graph_trace_and_blog_tool(client, auth_headers, app, monkeypatch):
    app.config['GEMINI_API_KEY'] = 'test-key'
    app.config['CHAT_DAILY_LIMIT'] = 50

    user = User.query.first()
    art = Article(
        title='Nginx SSE 调优实战',
        content='在 Nginx 中配置 proxy_buffering off 可以让 SSE 流式输出不卡顿。',
        author_id=user.id,
    )
    db.session.add(art)
    db.session.commit()

    class FakeModel:
        def __init__(self):
            self.calls = 0

        def next(self, messages, tool_specs):
            self.calls += 1
            if self.calls == 1:
                return AssistantReply(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id='call_search_1',
                            name='search_blog_articles',
                            arguments={'query': 'Nginx SSE', 'module': 'all'},
                        )
                    ],
                )
            return AssistantReply(content='参考《Nginx SSE 调优实战》，关闭 proxy_buffering 即可。')

    monkeypatch.setattr(chat_routes, '_create_model', lambda api_key, model_name: FakeModel())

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
    assert 'TRACE_STEP' in types
    assert 'TEXT_MESSAGE_CONTENT' in types
    assert types[-1] == 'RUN_FINISHED'

    trace_nodes = [e['step']['node'] for e in events if e['type'] == 'TRACE_STEP']
    assert trace_nodes == ['memory', 'model', 'tools', 'model', 'publish', 'done']

    content = ''.join(e['delta'] for e in events if e['type'] == 'TEXT_MESSAGE_CONTENT')
    assert 'proxy_buffering' in content

    snapshots = [e['snapshot'] for e in events if e['type'] == 'STATE_SNAPSHOT']
    final_snap = snapshots[-1]
    assert final_snap['steps'] == 2
    assert final_snap['quota']['used'] == 1
    assert final_snap['quota']['remaining'] == 49
    assert any(a['title'] == 'Nginx SSE 调优实战' for a in final_snap['cited_articles'])


def test_chat_agent_remembers_sqlite_preference(client, auth_headers, app, monkeypatch):
    app.config['GEMINI_API_KEY'] = 'test-key'

    class FakePrefModel:
        def __init__(self):
            self.calls = 0

        def next(self, messages, tool_specs):
            self.calls += 1
            if self.calls == 1:
                return AssistantReply(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id='call_pref_1',
                            name='remember_preference',
                            arguments={'scope': 'AI 知识库', 'quote': '以后默认只看 AI 知识库'},
                        )
                    ],
                )
            return AssistantReply(content='已记住，以后默认检索「AI 知识库」模块。')

    monkeypatch.setattr(chat_routes, '_create_model', lambda api_key, model_name: FakePrefModel())

    resp = client.post(
        '/api/chat',
        headers=auth_headers,
        json={'message': '以后默认只看 AI 知识库'},
    )
    assert resp.status_code == 200
    _ = resp.data

    quota_resp = client.get('/api/chat/quota', headers=auth_headers)
    assert quota_resp.status_code == 200
    mem = quota_resp.get_json()['memory']
    assert mem is not None
    assert mem['scope'] == 'AI 知识库'


def test_chat_daily_limit_50_enforced(client, auth_headers, app):
    app.config['GEMINI_API_KEY'] = 'test-key'
    app.config['CHAT_DAILY_LIMIT'] = 50

    user = User.query.first()
    usage = ChatUsage(user_id=user.id, usage_date=chat_routes._today_str(), count=50)
    db.session.add(usage)
    db.session.commit()

    resp = client.post('/api/chat', headers=auth_headers, json={'message': '第 51 次请求'})
    assert resp.status_code == 429
    data = resp.get_json()
    assert data['quota']['used'] == 50
    assert data['quota']['remaining'] == 0


def test_gemini_payload_preserves_thought_signature():
    from app.agent.model import _to_gemini_payload

    reply = AssistantReply(
        content=None,
        tool_calls=[
            ToolCall(
                id='call_sig_1',
                name='search_blog_articles',
                arguments={'query': 'Flask'},
                thought_signature='sig_abc123_xyz',
            )
        ],
    )
    messages = [
        {'role': 'user', 'content': '查一下 Flask 相关文章'},
        reply.to_dict(),
        {
            'role': 'tool',
            'tool_call_id': 'call_sig_1',
            'name': 'search_blog_articles',
            'content': json.dumps({'ok': True, 'articles': []}),
        },
    ]

    payload = _to_gemini_payload(messages, [])
    model_turn = payload['contents'][1]
    assert model_turn['role'] == 'model'
    fc_part = model_turn['parts'][0]
    assert fc_part['functionCall']['name'] == 'search_blog_articles'
    assert fc_part['thoughtSignature'] == 'sig_abc123_xyz'

