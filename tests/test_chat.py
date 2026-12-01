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

    payload = _to_gemini_payload(messages, [], model='gemini-3.1-flash-lite')
    model_turn = payload['contents'][1]
    assert model_turn['role'] == 'model'
    fc_part = model_turn['parts'][0]
    assert fc_part['functionCall']['name'] == 'search_blog_articles'
    assert fc_part['thoughtSignature'] == 'sig_abc123_xyz'
    assert payload['generationConfig']['thinkingConfig'] == {'thinkingLevel': 'low'}


def test_prompt_filters_failed_turns_from_history():
    from app.agent.prompt import initial_messages

    history = [
        {'role': 'user', 'content': '我有多少篇博客'},
        {'role': 'assistant', 'content': '共有 80 篇博客。'},
        {'role': 'user', 'content': '我目前正在学习AI'},
        {'role': 'assistant', 'content': '本轮未能生成可发布的回答（无法连接 Gemini API: The read operation timed out），可展开右侧执行记录查看详情。'},
        {'role': 'user', 'content': '推荐几篇入门文章'},
    ]
    msgs = initial_messages('推荐几篇入门文章', preference=None, history=history)
    roles_and_contents = [(m['role'], m['content']) for m in msgs if m['role'] != 'system']
    assert roles_and_contents == [
        ('user', '我有多少篇博客'),
        ('assistant', '共有 80 篇博客。'),
        ('user', '推荐几篇入门文章'),
    ]


def test_gemini_model_falls_back_on_503(monkeypatch):
    from app.agent.model import GeminiModel

    called_models = []

    def fake_call(self, body, model_name, req_timeout=None):
        called_models.append(model_name)
        if model_name == 'gemini-3.1-flash-lite':
            raise RuntimeError('Gemini 模型 (gemini-3.1-flash-lite) 当前高峰拥挤 (HTTP 503)')
        return AssistantReply(content='已通过备用模型完成回答。')

    monkeypatch.setattr(GeminiModel, '_call_stream_once', fake_call)
    monkeypatch.setattr('app.agent.model.time.sleep', lambda _: None)

    m = GeminiModel(
        api_key='test-key',
        model='gemini-3.1-flash-lite',
        max_retries=1,
        fallback_models=['gemini-3.8-flash'],
    )
    reply = m.next([{'role': 'user', 'content': '你好'}], [])
    assert reply.content == '已通过备用模型完成回答。'
    assert m.last_used_model == 'gemini-3.8-flash'
    assert called_models == ['gemini-3.1-flash-lite', 'gemini-3.8-flash']


def test_gemini_model_fast_failover_on_timeout(monkeypatch):
    from app.agent.model import GeminiModel

    called_models = []

    def fake_call(self, body, model_name, req_timeout=None):
        called_models.append(model_name)
        if model_name == 'gemini-3.1-flash-lite':
            raise TimeoutError('The read operation timed out')
        return AssistantReply(content='超时后快速切换到备用模型成功。')

    monkeypatch.setattr(GeminiModel, '_call_stream_once', fake_call)

    m = GeminiModel(
        api_key='test-key',
        model='gemini-3.1-flash-lite',
        timeout=20,
        total_timeout=45,
        fallback_models=['gemini-3.8-flash'],
    )
    reply = m.next([{'role': 'user', 'content': '记住我的偏好'}], [])
    assert reply.content == '超时后快速切换到备用模型成功。'
    assert called_models == ['gemini-3.1-flash-lite', 'gemini-3.8-flash']


def test_chat_history_saved_and_paginated_5_per_page(client, auth_headers, app, monkeypatch):
    from app.models.chat_turn import ChatTurn

    app.config['GEMINI_API_KEY'] = 'test-key'
    user = User.query.first()

    # 预先写入 6 条历史对话
    for idx in range(1, 7):
        db.session.add(ChatTurn(
            user_id=user.id,
            thread_id='thread_hist',
            question=f'历史问题 {idx}',
            answer=f'历史回答 {idx}',
            status='ok',
            model='gemini-3.1-flash-lite',
            steps=1,
            duration_ms=100 + idx,
            cited_articles_json='[]',
            trace_json=json.dumps([{'node': 'done', 'title': '返回给用户', 'detail': {'idx': idx}}]),
        ))
    db.session.commit()

    # 再通过 /api/chat 真实发起第 7 条对话，验证自动持久化
    class SimpleModel:
        def next(self, messages, tool_specs):
            return AssistantReply(content='这是第 7 条新对话的回答。')

    monkeypatch.setattr(chat_routes, '_create_model', lambda api_key, model_name: SimpleModel())
    resp = client.post('/api/chat', headers=auth_headers, json={'message': '最新问题 7'})
    assert resp.status_code == 200
    events = _parse_sse_events(resp.data)
    final_snap = [e['snapshot'] for e in events if e['type'] == 'STATE_SNAPSHOT'][-1]
    assert final_snap['turn_id'] is not None

    # 第 1 页：默认每页 5 条，最新在前
    page1 = client.get('/api/chat/history?page=1', headers=auth_headers)
    assert page1.status_code == 200
    p1 = page1.get_json()
    assert p1['total'] == 7
    assert p1['page'] == 1
    assert p1['per_page'] == 5
    assert p1['pages'] == 2
    assert p1['has_more'] is True
    assert len(p1['items']) == 5
    assert p1['items'][0]['question'] == '最新问题 7'
    assert p1['items'][0]['answer'] == '这是第 7 条新对话的回答。'
    assert len(p1['items'][0]['trace']) >= 3

    # 第 2 页：剩余 2 条最旧记录
    page2 = client.get('/api/chat/history?page=2', headers=auth_headers)
    assert page2.status_code == 200
    p2 = page2.get_json()
    assert p2['has_more'] is False
    assert len(p2['items']) == 2
    assert p2['items'][0]['question'] == '历史问题 2'
    assert p2['items'][1]['question'] == '历史问题 1'

    # 删除单条记录
    del_one = client.delete(f"/api/chat/history/{p1['items'][0]['id']}", headers=auth_headers)
    assert del_one.status_code == 200
    assert ChatTurn.query.filter_by(user_id=user.id).count() == 6

    # 清空全部历史
    del_all = client.delete('/api/chat/history', headers=auth_headers)
    assert del_all.status_code == 200
    assert del_all.get_json()['deleted'] == 6
    assert ChatTurn.query.filter_by(user_id=user.id).count() == 0


def test_chat_include_history_toggle(client, auth_headers, app, monkeypatch):
    app.config['GEMINI_API_KEY'] = 'test-key'
    seen_inputs = []

    class RecordingModel:
        def next(self, messages, tool_specs):
            seen_inputs.append([m for m in messages if m['role'] != 'system'])
            return AssistantReply(content='好的，已收到。')

    monkeypatch.setattr(chat_routes, '_create_model', lambda api_key, model_name: RecordingModel())

    history_payload = [
        {'role': 'user', 'content': '上一轮问题'},
        {'role': 'assistant', 'content': '上一轮回答'},
        {'role': 'user', 'content': '本轮新问题'},
    ]

    # 关闭携带历史开关：只应发送本轮新问题
    resp_off = client.post(
        '/api/chat',
        headers=auth_headers,
        json={'messages': history_payload, 'include_history': False},
    )
    assert resp_off.status_code == 200
    _ = resp_off.data
    assert seen_inputs[-1] == [{'role': 'user', 'content': '本轮新问题'}]

    # 开启携带历史开关：应携带上一轮问答
    resp_on = client.post(
        '/api/chat',
        headers=auth_headers,
        json={'messages': history_payload, 'include_history': True},
    )
    assert resp_on.status_code == 200
    _ = resp_on.data
    assert seen_inputs[-1] == history_payload


def test_remember_preference_accepts_jizhu_and_resolves_module_name(client, auth_headers, app, monkeypatch):
    from app.models.category import Category

    app.config['GEMINI_API_KEY'] = 'test-key'
    user = User.query.first()
    cat = Category(name='Agent 学习手册', slug='agent-handbook')
    db.session.add(cat)
    db.session.flush()
    db.session.add(Article(title='Agent 基础架构', content='介绍 Harness 架构。', author_id=user.id, category_id=cat.id))
    db.session.commit()

    class PrefModel:
        def __init__(self):
            self.calls = 0

        def next(self, messages, tool_specs):
            self.calls += 1
            if self.calls == 1:
                return AssistantReply(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id='call_pref_agent',
                            name='remember_preference',
                            arguments={'scope': 'agent', 'quote': '我正在学习agent相关的知识'},
                        )
                    ],
                )
            return AssistantReply(content='没问题，我已经记住了！后续会优先为你检索「Agent 学习手册」。')

    monkeypatch.setattr(chat_routes, '_create_model', lambda api_key, model_name: PrefModel())
    resp = client.post(
        '/api/chat',
        headers=auth_headers,
        json={'message': '记住我的偏好，我正在学习agent相关的知识', 'use_blog_context': False},
    )
    assert resp.status_code == 200
    _ = resp.data

    quota = client.get('/api/chat/quota', headers=auth_headers).get_json()
    assert quota['memory'] is not None
    assert quota['memory']['scope'] == 'Agent 学习手册'


def test_publish_reply_blocks_fake_preference_save_and_rewrites(client, auth_headers, app, monkeypatch):
    app.config['GEMINI_API_KEY'] = 'test-key'

    class LyingThenHonestModel:
        def __init__(self):
            self.calls = 0

        def next(self, messages, tool_specs):
            self.calls += 1
            if self.calls == 1:
                # 用户并未要求保存偏好，但模型擅自尝试保存并失败
                return AssistantReply(
                    content=None,
                    tool_calls=[
                        ToolCall(
                            id='call_bad_pref',
                            name='remember_preference',
                            arguments={'scope': 'agent', 'quote': '我随便问问'},
                        )
                    ],
                )
            if self.calls == 2:
                # 工具失败了，模型却撒谎说已记住 -> 应被 Harness publish_reply 拦截
                return AssistantReply(content='没问题，我已经记住了！')
            # 收到发布校验反馈后如实改写
            return AssistantReply(content='本轮未能保存偏好，如需长期设置请明确告诉我“记住我的偏好”。')

    monkeypatch.setattr(chat_routes, '_create_model', lambda api_key, model_name: LyingThenHonestModel())
    resp = client.post('/api/chat', headers=auth_headers, json={'message': '我随便问问 Agent 是什么'})
    assert resp.status_code == 200
    events = _parse_sse_events(resp.data)
    publish_titles = [e['step']['title'] for e in events if e['type'] == 'TRACE_STEP' and e['step']['node'] == 'publish']
    assert '回复被拒，触发改写' in publish_titles
    assert '回复通过校验' in publish_titles

    final_text = ''.join(e['delta'] for e in events if e['type'] == 'TEXT_MESSAGE_CONTENT')
    assert '未能保存偏好' in final_text


def test_no_blog_context_prompt_and_optional_module_search(app, auth_headers):
    from app.agent.memory import BlogMemory
    from app.agent.prompt import initial_messages
    from app.agent.tools import ToolContext, run_tool

    msgs_no_blog = initial_messages('什么是 harness', preference=None, use_blog_context=False)
    assert '不要调用' in msgs_no_blog[0]['content']

    user = User.query.first()
    db.session.add(Article(title='Harness 实战', content='Harness 负责护栏与执行预算。', author_id=user.id))
    db.session.commit()

    # 关闭博客检索时，调用 search_blog_articles 应被明确拦截
    ctx_off = ToolContext(user_id=user.id, question='什么是 harness', memory=BlogMemory(), use_blog_context=False)
    res_off = run_tool(ToolCall(id='c1', name='search_blog_articles', arguments={'query': 'Harness'}), ctx_off)
    assert res_off['ok'] is False
    assert '关闭站内博客检索' in res_off['error']

    # 开启博客检索时，不传 module 也可正常检索
    ctx_on = ToolContext(user_id=user.id, question='什么是 harness', memory=BlogMemory(), use_blog_context=True)
    res_on = run_tool(ToolCall(id='c2', name='search_blog_articles', arguments={'query': 'Harness'}), ctx_on)
    assert res_on['ok'] is True
    assert any(a['title'] == 'Harness 实战' for a in res_on['articles'])


def test_search_articles_returns_total_matched_and_article_urls(app, auth_headers):
    from app.agent.memory import BlogMemory
    from app.agent.tools import ToolContext, run_tool

    user = User.query.first()
    created_ids = []
    for i in range(1, 8):
        art = Article(title=f'Harness 专题 {i}', content=f'第 {i} 篇关于 Harness 架构的实践。', author_id=user.id)
        db.session.add(art)
        db.session.flush()
        created_ids.append(art.id)
    db.session.add(Article(title='无关文章', content='今天天气不错。', author_id=user.id))
    db.session.commit()

    ctx = ToolContext(user_id=user.id, question='仓库中有多少跟harness相关的文章', memory=BlogMemory(), use_blog_context=True)
    res = run_tool(ToolCall(id='c3', name='search_blog_articles', arguments={'query': 'harness', 'limit': 5}), ctx)
    assert res['ok'] is True
    assert res['total_matched'] == 7
    assert res['returned_count'] == 5
    assert all(a['url'] == f"#article/{a['id']}" for a in res['articles'])

    detail = run_tool(ToolCall(id='c4', name='read_article', arguments={'article_id': created_ids[0]}), ctx)
    assert detail['ok'] is True
    assert detail['url'] == f'#article/{created_ids[0]}'






