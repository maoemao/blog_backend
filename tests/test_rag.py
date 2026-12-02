from app import db
from app.agent import rag as rag_mod
from app.agent.memory import BlogMemory
from app.agent.tools import ToolContext, run_tool
from app.agent.types import ToolCall
from app.models.article import Article
from app.models.article_chunk import ArticleChunk
from app.models.user import User


def _fake_embed_texts(texts, api_key, model=None, task_type='RETRIEVAL_DOCUMENT', output_dim=768, timeout=25):
    """
    确定性轻量假 Embedding（4 维语义空间）：
    - 维度 0: 护栏 / 幻觉 / 校验 / 安全
    - 维度 1: 记忆 / 偏好 / SQLite
    - 维度 2: 流式 / SSE / Nginx / 超时
    - 维度 3: 其他默认维度
    """
    vectors = []
    for t in texts:
        low = t.lower()
        v = [0.05, 0.05, 0.05, 0.05]
        if any(k in low for k in ('护栏', '幻觉', '胡说八道', '校验', 'harness', 'guardrail')):
            v[0] += 1.0
        if any(k in low for k in ('记忆', '偏好', 'sqlite', 'memory')):
            v[1] += 1.0
        if any(k in low for k in ('流式', 'sse', 'nginx', '超时', '断流')):
            v[2] += 1.0
        if sum(v) <= 0.25:
            v[3] += 1.0
        vectors.append(rag_mod.normalize_vector(v))
    return vectors


def test_chunk_markdown_respects_headings_and_overlap():
    md = (
        '## 第一节：输出护栏\n'
        + ('输出护栏用于拦截模型虚报和幻觉。' * 25)
        + '\n\n## 第二节：长期记忆\n'
        + '长期记忆保存在 SQLite 中，支持跨会话读取。'
    )
    chunks = rag_mod.chunk_markdown('Agent 架构指南', md, chunk_size=220, overlap=40)
    assert len(chunks) >= 3
    assert chunks[0]['heading'] == '第一节：输出护栏'
    assert chunks[-1]['heading'] == '第二节：长期记忆'
    assert 'SQLite' in chunks[-1]['content']


def test_rag_incremental_indexing_and_hybrid_semantic_recall(client, auth_headers, app, monkeypatch):
    app.config['GEMINI_API_KEY'] = 'test-key'
    monkeypatch.setattr(rag_mod, 'embed_texts', _fake_embed_texts)

    user = User.query.first()
    art_guard = Article(
        title='权限边界与输出护栏实战',
        content='## 核心机制\n通过发布校验门控（Output Guardrail）拦截工具失败后的虚报行为，提升系统可靠性。',
        author_id=user.id,
    )
    art_sse = Article(
        title='Nginx SSE 流式调优',
        content='## 代理配置\n配置 proxy_buffering off 与合理超时避免 HTTP/2 断流。',
        author_id=user.id,
    )
    db.session.add_all([art_guard, art_sse])
    db.session.commit()

    # 1. 首次调用 /api/chat/rag/reindex：应全量索引 2 篇
    r1 = client.post('/api/chat/rag/reindex', headers=auth_headers, json={})
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1['indexed'] == 2
    assert d1['skipped'] == 0
    assert d1['rag']['ready'] is True
    assert d1['rag']['indexed_articles'] == 2
    assert d1['rag']['total_chunks'] >= 2

    # 2. 再次增量调用：内容未变应全部跳过
    r2 = client.post('/api/chat/rag/reindex', headers=auth_headers, json={'force': False})
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2['indexed'] == 0
    assert d2['skipped'] == 2

    # 3. 语义近义词检索测试：提问“怎么防止模型胡说八道”（文章里完全没出现“胡说八道”四字）
    ctx = ToolContext(user_id=user.id, question='怎么防止模型胡说八道', memory=BlogMemory(), use_blog_context=True)
    res = run_tool(ToolCall(id='rag_1', name='search_blog_articles', arguments={'query': '怎么防止模型胡说八道'}), ctx)
    assert res['ok'] is True
    assert res['mode'] == 'hybrid'
    assert res['matched'] is True
    assert len(res['chunks']) >= 1
    assert res['chunks'][0]['article_id'] == art_guard.id
    assert res['chunks'][0]['url'] == f'#article/{art_guard.id}'
    assert res['chunks'][0]['score'] > 0.8
    assert res['articles'][0]['id'] == art_guard.id
    assert 'vector' in res['articles'][0]['matched_by']

    # 4. 删除文章时应自动清理对应的 ArticleChunk
    del_resp = client.delete(f'/api/articles/{art_guard.id}', headers=auth_headers)
    assert del_resp.status_code == 200
    assert ArticleChunk.query.filter_by(article_id=art_guard.id).count() == 0


def test_rag_status_and_graceful_fallback_when_unindexed(client, auth_headers, app):
    app.config['GEMINI_API_KEY'] = ''
    user = User.query.first()
    db.session.add(Article(title='Harness 实战笔记', content='介绍 Harness 步数预算。', author_id=user.id))
    db.session.commit()

    status_resp = client.get('/api/chat/rag/status', headers=auth_headers)
    assert status_resp.status_code == 200
    st = status_resp.get_json()
    assert st['ready'] is False
    assert st['total_chunks'] == 0

    # 未建索引且无 API Key 时，search_blog_articles 应自动降级为关键词检索且照常命中
    ctx = ToolContext(user_id=user.id, question='Harness', memory=BlogMemory(), use_blog_context=True)
    res = run_tool(ToolCall(id='rag_fb', name='search_blog_articles', arguments={'query': 'Harness'}), ctx)
    assert res['ok'] is True
    assert res['mode'] == 'keyword_fallback'
    assert res['total_matched'] == 1
    assert res['articles'][0]['title'] == 'Harness 实战笔记'


def test_rag_batch_limit_resumable_indexing(client, auth_headers, app, monkeypatch):
    app.config['GEMINI_API_KEY'] = 'test-key'
    monkeypatch.setattr(rag_mod, 'embed_texts', _fake_embed_texts)

    user = User.query.first()
    for i in range(1, 6):
        db.session.add(Article(title=f'RAG 文章 {i}', content=f'关于护栏与记忆的第 {i} 篇内容。', author_id=user.id))
    db.session.commit()

    # 第 1 批限 2 篇 -> 剩余 3 篇
    b1 = client.post('/api/chat/rag/reindex', headers=auth_headers, json={'batch_limit': 2}).get_json()
    assert b1['indexed'] == 2
    assert b1['remaining_unindexed'] == 3

    # 第 2 批再限 2 篇 -> 自动跳过前 2 篇，新增 2 篇，剩余 1 篇
    b2 = client.post('/api/chat/rag/reindex', headers=auth_headers, json={'batch_limit': 2}).get_json()
    assert b2['indexed'] == 2
    assert b2['skipped'] == 2
    assert b2['remaining_unindexed'] == 1

    # 第 3 批收尾最后 1 篇 -> 剩余 0 篇
    b3 = client.post('/api/chat/rag/reindex', headers=auth_headers, json={'batch_limit': 2}).get_json()
    assert b3['indexed'] == 1
    assert b3['remaining_unindexed'] == 0


def test_fts5_bm25_ranks_title_match_higher_and_auto_tagger_works(client, auth_headers, app):
    from app.agent.fts import fts_bm25_search, rebuild_fts_index
    from app.utils.auto_tagger import extract_auto_tags

    tags = extract_auto_tags(
        'Hybrid RAG 与 SQLite FTS5 实战',
        '本文介绍通过 Embedding 向量、RRF 融合和 Nginx SSE 搭建个人博客 AI Agent。',
        module_name='AI聊天模块',
    )
    assert 'RAG' in tags
    assert 'SQLite' in tags
    assert len(tags) <= 4

    user = User.query.first()
    art_body_only = Article(
        title='日常随笔记录',
        content='今天顺便提了一下 harness 这个概念，没有深入展开。',
        author_id=user.id,
    )
    art_title_match = Article(
        title='Harness 架构与输出护栏深度实战',
        content='Harness 负责护栏、步数预算与输出校验。',
        author_id=user.id,
    )
    db.session.add_all([art_body_only, art_title_match])
    db.session.commit()

    rebuild_fts_index()
    hits = fts_bm25_search('Harness', limit=5)
    assert len(hits) >= 2
    assert hits[0]['article_id'] == art_title_match.id


def test_publish_reply_blocks_fabricated_article_links_and_feedback_api(client, auth_headers, app):
    import pytest
    from app.agent.harness import publish_reply
    from app.models.chat_turn import ChatTurn

    facts = {
        'f1': {
            'kind': 'articles',
            'articles': [{'id': 12, 'title': '真实文章', 'module': 'AI聊天模块', 'url': '#article/12', 'matched': True}],
        }
    }
    # 引用真实 ID 12 应通过
    ok_res = publish_reply('推荐阅读 [《真实文章》](#article/12)。', facts)
    assert ok_res['cited_articles'][0]['id'] == 12

    # 编造不存在的 ID 999 应被护栏拦截
    with pytest.raises(ValueError, match='999'):
        publish_reply('推荐阅读 [《编造文章》](#article/999)。', facts)

    # 验证 👍 / 👎 反馈接口
    user = User.query.first()
    turn = ChatTurn(user_id=user.id, thread_id='t1', question='Q', answer='A')
    db.session.add(turn)
    db.session.commit()

    fb_resp = client.post(f'/api/chat/history/{turn.id}/feedback', headers=auth_headers, json={'feedback': 'up'})
    assert fb_resp.status_code == 200
    assert fb_resp.get_json()['feedback'] == 'up'

    hist = client.get('/api/chat/history?page=1', headers=auth_headers).get_json()
    assert hist['items'][0]['feedback'] == 'up'


