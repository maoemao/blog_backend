from app.agent.types import AssistantReply
from app.routes import chat as chat_routes
from app.utils.logger import init_structured_logger, log_event


def test_logs_requires_auth(client):
    resp = client.get('/api/logs')
    assert resp.status_code == 401


def test_logs_capture_api_and_sse_lifecycle(client, auth_headers, app, tmp_path, monkeypatch):
    log_file = tmp_path / 'test_app.jsonl'
    init_structured_logger(str(log_file))

    app.config['GEMINI_API_KEY'] = 'test-key'
    app.config['CHAT_DAILY_LIMIT'] = 50

    # 1. 触发一次普通 API 请求
    r_api = client.get('/api/tags')
    assert r_api.status_code == 200

    # 2. 触发一次 Agent SSE 对话
    class FakeModel:
        def next(self, messages, tool_specs):
            return AssistantReply(content='你好，日志测试成功。')

    monkeypatch.setattr(chat_routes, '_create_model', lambda api_key, model_name: FakeModel())
    r_sse = client.post(
        '/api/chat',
        headers=auth_headers,
        json={'message': '测试日志记录', 'use_blog_context': False},
    )
    assert r_sse.status_code == 200
    _ = r_sse.data  # 完整消费流式响应，触发 SSE_END

    # 3. 验证按 SSE 分类筛选并包含完整 response 回复文本
    resp_sse = client.get('/api/logs?category=sse&page=1&per_page=20', headers=auth_headers)
    assert resp_sse.status_code == 200
    sse_data = resp_sse.get_json()
    assert sse_data['per_page'] == 20
    assert sse_data['page'] == 1
    sse_items = sse_data['items']
    sse_events = [item['event'] for item in sse_items]
    assert 'SSE_START' in sse_events
    assert 'SSE_FIRST_TOKEN' in sse_events
    assert 'SSE_END' in sse_events

    end_item = next(item for item in sse_items if item['event'] == 'SSE_END')
    assert end_item['meta']['steps'] == 1
    assert end_item['meta']['chars'] == len('你好，日志测试成功。')
    assert end_item['meta']['response'] == '你好，日志测试成功。'

    # 4. 验证按 API 分类筛选包含 response 响应体，且不包含 /api/logs 自身刷屏
    resp_api = client.get('/api/logs?category=api&page=1&per_page=20', headers=auth_headers)
    assert resp_api.status_code == 200
    api_items = resp_api.get_json()['items']
    api_paths = [item['meta'].get('path') for item in api_items]
    assert '/api/tags' in api_paths
    assert '/api/logs' not in api_paths
    tags_log = next(item for item in api_items if item['meta'].get('path') == '/api/tags')
    assert 'response' in tags_log['meta']
    assert isinstance(tags_log['meta']['response'], list)


def test_logs_pagination_20_per_page(client, auth_headers, tmp_path):
    log_file = tmp_path / 'test_paging.jsonl'
    init_structured_logger(str(log_file))

    for i in range(25):
        log_event(category='api', event='HTTP_REQUEST', message=f'req-{i}', meta={'idx': i})

    r1 = client.get('/api/logs?category=api&page=1', headers=auth_headers)
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1['per_page'] == 20
    assert d1['page'] == 1
    assert d1['total'] == 25
    assert d1['pages'] == 2
    assert len(d1['items']) == 20
    assert d1['items'][0]['meta']['idx'] == 24  # 最新在前

    r2 = client.get('/api/logs?category=api&page=2', headers=auth_headers)
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2['page'] == 2
    assert len(d2['items']) == 5
    assert d2['items'][-1]['meta']['idx'] == 0
