"""
SQLite 轻量级 Hybrid RAG 引擎（零第三方依赖，直接运行在 1 GB VPS 上）。

推荐精读顺序：
1. 切块（Chunking）：chunk_markdown -> _split_long_block
2. 数学工具（归一化与相似度）：normalize_vector -> cosine_similarity
3. 向量化（Embedding API）：embed_texts
4. 离线增量索引（Indexing）：index_article -> reindex_all_articles -> get_rag_stats
5. 在线语义召回（Retrieval）：vector_search_chunks
"""

import hashlib
import json
import math
import os
import re
import ssl
import time
from datetime import datetime
from typing import Any

from flask import current_app

from app import db
from app.agent.model import GEMINI_API_HOST, _IPv4HTTPSConnection
from app.models.article import Article
from app.models.article_chunk import ArticleChunk

# ===== RAG 核心超参数（可根据实际博客长度与召回效果微调） =====
# 默认使用 Google 官方稳定文本 Embedding 模型（支持 100+ 语言与 MRL 降维）
DEFAULT_EMBEDDING_MODEL = 'gemini-embedding-001'
# 输出向量维度：768 维在效果与存储体积之间最均衡（单条约 3 KB，800 条仅 ~2.4 MB）
DEFAULT_EMBEDDING_DIM = 768
# 单个切片目标最大字符数：太短丢上下文，太长稀释局部语义
CHUNK_SIZE = 550
# 相邻切片重叠字符数（Overlap）：防止关键信息恰好落在切分边界被拦腰截断
CHUNK_OVERLAP = 80
# 单次 batchEmbedContents 批量发送的文本数（官方上限 100，取 32 兼顾速度与单次超时风险）
EMBED_BATCH_SIZE = 32


def get_embedding_model() -> str:
    """读取 Embedding 模型配置：优先 Flask config，其次环境变量，最后兜底默认值"""
    try:
        cfg_val = current_app.config.get('GEMINI_EMBEDDING_MODEL')
    except RuntimeError:
        cfg_val = None
    return (cfg_val or os.environ.get('GEMINI_EMBEDDING_MODEL') or DEFAULT_EMBEDDING_MODEL).strip()


def get_api_key() -> str:
    """读取 Gemini API Key（复用聊天模块同一把 Key，无需额外申请）"""
    try:
        cfg_val = current_app.config.get('GEMINI_API_KEY')
    except RuntimeError:
        cfg_val = None
    return (cfg_val or os.environ.get('GEMINI_API_KEY') or '').strip()


def _article_content_hash(title: str, content: str) -> str:
    """对文章标题+正文计算 SHA-256 指纹，用于增量索引时判断内容是否发生变化"""
    payload = f'{(title or "").strip()}\n{(content or "").strip()}'
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def normalize_vector(vec: list[float]) -> list[float]:
    """
    L2 归一化：把向量缩放为单位向量（模长为 1）。

    为什么必须做 L2 归一化？
    1. gemini-embedding-001 在使用非 3072 维（如 768 维）时，官方要求手动 L2 归一化才能保证相似度质量；
    2. 归一化后，两个单位向量的余弦相似度 cos(a, b) = (a·b) / (|a||b|) 直接简化为点积 a·b，
       在线查询时无需对每个切片重复开平方，计算速度更快。
    """
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if norm <= 1e-12:
        return [0.0 for _ in vec]
    # 保留 6 位小数即可保持足够精度，同时减小 SQLite 中 JSON 文本体积
    return [round(float(x) / norm, 6) for x in vec]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    """计算两个已归一化向量的余弦相似度（取值范围 [-1, 1]，越接近 1 表示语义越相近）"""
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def _split_long_block(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """
    对单个超长 Markdown 章节做二级切分（优先按自然段落聚合，单段超长再按滑窗硬切）。
    保留 overlap 重叠尾部，让下一块开头能衔接到上一块的末尾语境。
    """
    clean = (text or '').strip()
    if not clean:
        return []
    if len(clean) <= chunk_size:
        return [clean]

    # 按空行拆成自然段落，尽量保持每个段落语义完整
    paragraphs = [p.strip() for p in re.split(r'\n{2,}', clean) if p.strip()]
    chunks: list[str] = []
    buf = ''

    for para in paragraphs:
        # 特殊情况：单个段落（如大段代码或超长表格）本身就超过 chunk_size，按步长滑窗切分
        if len(para) > chunk_size:
            if buf:
                chunks.append(buf)
                buf = ''
            step = max(100, chunk_size - overlap)
            for start in range(0, len(para), step):
                part = para[start:start + chunk_size].strip()
                if part:
                    chunks.append(part)
                if start + chunk_size >= len(para):
                    break
            continue

        # 常规情况：尽量把相邻短段落合并到同一个 Chunk 中，直到接近 chunk_size
        candidate = f'{buf}\n\n{para}' if buf else para
        if len(candidate) <= chunk_size:
            buf = candidate
        else:
            if buf:
                chunks.append(buf)
            # 从上一块末尾截取最多 overlap 个字符作为新块的上下文衔接
            tail = buf[-overlap:].strip() if (buf and overlap > 0) else ''
            buf = f'{tail}\n\n{para}'.strip() if (tail and len(tail) + len(para) + 2 <= chunk_size) else para

    if buf:
        chunks.append(buf)
    return chunks


def chunk_markdown(title: str, content: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[dict[str, str]]:
    """
    Markdown 标题感知切块器（比纯定长切块更适合技术博客）：
    1. 逐行扫描并维护 in_code_block 状态，防止把代码块里的 `# 注释` 误判为章节标题；
    2. 遇到 `# / ## / ###` 标题时切出独立的逻辑小节，并记录小节标题 heading；
    3. 对每个逻辑小节再调用 _split_long_block 控制长度；
    4. 返回 [{'heading': '章节标题', 'content': '切片正文'}, ...]。
    """
    text = (content or '').replace('\r\n', '\n').strip()
    if not text:
        return [{'heading': title or '', 'content': title or ''}] if title else []

    sections: list[tuple[str, list[str]]] = []
    cur_heading = (title or '').strip()
    cur_lines: list[str] = []
    in_code_block = False

    for line in text.split('\n'):
        stripped = line.strip()
        if stripped.startswith('```'):
            in_code_block = not in_code_block
            cur_lines.append(line)
            continue

        # 仅在非代码块内识别 1~3 级标题作为切分点
        if not in_code_block:
            hm = re.match(r'^#{1,3}\s+(.+?)\s*$', stripped)
            if hm:
                if cur_lines and '\n'.join(cur_lines).strip():
                    sections.append((cur_heading, cur_lines))
                cur_heading = hm.group(1).strip()[:180]
                cur_lines = []
                continue
        cur_lines.append(line)

    if cur_lines and '\n'.join(cur_lines).strip():
        sections.append((cur_heading, cur_lines))

    results: list[dict[str, str]] = []
    for heading, lines in sections:
        body = '\n'.join(lines).strip()
        for part in _split_long_block(body, chunk_size=chunk_size, overlap=overlap):
            results.append({'heading': heading, 'content': part})

    if not results and title:
        results.append({'heading': title, 'content': title})
    return results


def embed_texts(
    texts: list[str],
    api_key: str,
    model: str | None = None,
    task_type: str = 'RETRIEVAL_DOCUMENT',
    output_dim: int = DEFAULT_EMBEDDING_DIM,
    timeout: int = 25,
) -> list[list[float]]:
    """
    调用 Gemini 官方 REST batchEmbedContents 接口批量生成向量（零第三方 SDK 依赖）。

    关键细节：
    - 复用强制 IPv4 的 _IPv4HTTPSConnection，避免 VPS 上 IPv6 路由不通导致 60 秒卡死；
    - 非对称检索区分 taskType：建文档索引用 RETRIEVAL_DOCUMENT，用户提问用 RETRIEVAL_QUERY；
    - 若切换到 gemini-embedding-2，官方不支持 taskType 字段，代码会自动跳过该字段；
    - 返回的所有向量都经过 normalize_vector L2 归一化。
    """
    if not texts:
        return []
    if not api_key:
        raise RuntimeError('未配置 GEMINI_API_KEY，无法生成向量')

    model_name = (model or get_embedding_model()).strip()
    supports_task_type = not model_name.startswith('gemini-embedding-2')
    path = f'/v1beta/models/{model_name}:batchEmbedContents'
    headers = {
        'Content-Type': 'application/json; charset=utf-8',
        'Connection': 'close',
        'x-goog-api-key': api_key,
    }

    all_vectors: list[list[float]] = []
    # 分批请求，避免单次请求体过大或超过接口单批上限
    for start in range(0, len(texts), EMBED_BATCH_SIZE):
        batch = texts[start:start + EMBED_BATCH_SIZE]
        reqs = []
        for t in batch:
            item: dict[str, Any] = {
                'model': f'models/{model_name}',
                'content': {'parts': [{'text': t[:6000]}]},
                'outputDimensionality': output_dim,
            }
            if supports_task_type and task_type:
                item['taskType'] = task_type
            reqs.append(item)

        body = json.dumps({'requests': reqs}, ensure_ascii=False).encode('utf-8')
        data = None
        # 对 429 限流、503 拥挤或临时网络抖动自动做指数退避重试（2s -> 5s -> 10s）
        retry_delays = (2.0, 5.0, 10.0)
        for attempt in range(len(retry_delays) + 1):
            conn = _IPv4HTTPSConnection(
                GEMINI_API_HOST,
                443,
                timeout=timeout,
                context=ssl.create_default_context(),
            )
            try:
                conn.request('POST', path, body=body, headers=headers)
                resp = conn.getresponse()
                raw = resp.read().decode('utf-8', errors='replace')
                if resp.status == 200:
                    data = json.loads(raw)
                    break
                if resp.status in (429, 503) and attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    continue
                raise RuntimeError(f'Gemini Embedding 请求失败 (HTTP {resp.status}): {raw[:240]}')
            except OSError as exc:
                if attempt < len(retry_delays):
                    time.sleep(retry_delays[attempt])
                    continue
                raise RuntimeError(f'无法连接 Gemini Embedding API: {exc}') from exc
            finally:
                conn.close()

        embeddings = data.get('embeddings') or []
        if len(embeddings) != len(batch):
            raise RuntimeError(f'Embedding 返回数量不匹配：期望 {len(batch)}，实际 {len(embeddings)}')
        for emb in embeddings:
            vals = emb.get('values') or []
            all_vectors.append(normalize_vector(vals))

    return all_vectors


def delete_article_chunks(article_id: int) -> int:
    """删除指定文章的全部向量切片（文章删除或重建索引前调用）"""
    return ArticleChunk.query.filter_by(article_id=article_id).delete()


def index_article(
    article: Article,
    api_key: str,
    model: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """
    对单篇文章执行增量切块与向量入库：
    - 若 force=False 且已有同 content_hash + 同 embedding_model 的切片，则直接跳过（省时省额度）；
    - 否则重新切块、拼接标题/章节上下文送去 Embedding、删旧建新写入 SQLite。
    """
    model_name = (model or get_embedding_model()).strip()
    content_hash = _article_content_hash(article.title, article.content)

    if not force:
        existing = ArticleChunk.query.filter_by(article_id=article.id).first()
        if existing and existing.content_hash == content_hash and existing.embedding_model == model_name:
            count = ArticleChunk.query.filter_by(article_id=article.id).count()
            return {'action': 'skipped', 'article_id': article.id, 'chunks': count}

    chunks = chunk_markdown(article.title, article.content)
    if not chunks:
        delete_article_chunks(article.id)
        db.session.commit()
        return {'action': 'skipped', 'article_id': article.id, 'chunks': 0}

    # Contextual Chunking 技巧：向量化时显式带上文章标题和章节标题，让语义更完整
    embed_inputs = [
        f"标题：{article.title}\n章节：{c['heading']}\n内容：{c['content']}"
        for c in chunks
    ]
    vectors = embed_texts(embed_inputs, api_key=api_key, model=model_name, task_type='RETRIEVAL_DOCUMENT')

    # 替换该文章的旧切片，保证单篇文章内索引事务一致
    delete_article_chunks(article.id)
    now = datetime.utcnow()
    for idx, (chunk, vec) in enumerate(zip(chunks, vectors)):
        db.session.add(ArticleChunk(
            article_id=article.id,
            chunk_index=idx,
            heading=chunk['heading'][:200],
            content=chunk['content'],
            content_hash=content_hash,
            embedding_model=model_name,
            embedding_json=json.dumps(vec),
            updated_at=now,
        ))
    db.session.commit()
    return {'action': 'indexed', 'article_id': article.id, 'chunks': len(chunks)}


def reindex_all_articles(
    api_key: str,
    model: str | None = None,
    force: bool = False,
    batch_limit: int = 0,
    throttle_sec: float = 0.0,
) -> dict[str, Any]:
    """
    遍历全站文章批量构建索引（支持增量跳过、分批限量 batch_limit 与请求节流 throttle_sec）。
    - batch_limit > 0 时，每次调用最多实际调用 Embedding 索引 batch_limit 篇未索引/有变更的文章，
      避免一次建 80 篇撞上 Gemini RPM 限流或 Nginx 60s 请求超时；
    - 返回 remaining_unindexed 告诉前端是否还有剩余文章需要继续下一批。
    """
    model_name = (model or get_embedding_model()).strip()
    articles = Article.query.order_by(Article.id.asc()).all()

    indexed = 0
    skipped = 0
    failed = 0
    total_chunks = 0
    processed_new = 0
    errors: list[dict[str, Any]] = []

    for art in articles:
        # 若开启分批限量且本批已达到额度，提前结束，留给下一批继续断点续建
        if batch_limit > 0 and processed_new >= batch_limit:
            break
        try:
            res = index_article(art, api_key=api_key, model=model_name, force=force)
            if res['action'] == 'indexed':
                indexed += 1
                processed_new += 1
                if throttle_sec > 0:
                    time.sleep(throttle_sec)
            else:
                skipped += 1
            total_chunks += res['chunks']
        except Exception as exc:
            db.session.rollback()
            failed += 1
            processed_new += 1
            errors.append({'article_id': art.id, 'title': art.title, 'error': str(exc)[:220]})

    indexed_articles_now = db.session.query(ArticleChunk.article_id).filter_by(embedding_model=model_name).distinct().count()
    remaining_unindexed = max(0, len(articles) - indexed_articles_now)

    return {
        'model': model_name,
        'total_articles': len(articles),
        'indexed': indexed,
        'skipped': skipped,
        'failed': failed,
        'total_chunks': total_chunks,
        'remaining_unindexed': remaining_unindexed,
        'errors': errors[:5],
    }


def get_rag_stats() -> dict[str, Any]:
    """查询当前 RAG 向量索引覆盖率（供前端底部状态栏和 /api/chat/rag/status 展示）"""
    total_articles = Article.query.count()
    total_chunks = ArticleChunk.query.count()
    indexed_articles = db.session.query(ArticleChunk.article_id).distinct().count()
    return {
        'model': get_embedding_model(),
        'total_articles': total_articles,
        'indexed_articles': indexed_articles,
        'total_chunks': total_chunks,
        'ready': total_chunks > 0,
    }


def vector_search_chunks(
    query_text: str,
    allowed_article_ids: set[int] | None = None,
    top_k: int = 8,
    min_score: float = 0.35,
    max_per_article: int = 2,
    api_key: str | None = None,
    model: str | None = None,
) -> list[dict[str, Any]]:
    """
    在线语义检索主函数（Vector Search + 同文去重 + Parent-child 章节上下文扩展）：
    1. 先按当前 embedding_model（以及可选的模块文章 ID 白名单）取出候选切片；
    2. 把用户提问用 task_type='RETRIEVAL_QUERY' 向量化；
    3. 逐条计算余弦相似度，过滤掉低于 min_score 的低相关噪声；
    4. 按相似度降序筛选 Top-K，同时限制同一篇文章最多占 max_per_article 个名额（防单篇长文霸榜）；
    5. Parent-child 扩展：将命中切片与同文章同章节（heading）的相邻切片拼接为更完整的父块上下文（最多 580 字）。
    """
    q_clean = (query_text or '').strip()
    if not q_clean:
        return []

    key = (api_key if api_key is not None else get_api_key()).strip()
    if not key:
        return []

    model_name = (model or get_embedding_model()).strip()
    chunk_q = ArticleChunk.query.filter_by(embedding_model=model_name)
    if allowed_article_ids is not None:
        if not allowed_article_ids:
            return []
        chunk_q = chunk_q.filter(ArticleChunk.article_id.in_(allowed_article_ids))

    chunks = chunk_q.all()
    if not chunks:
        return []

    chunk_by_key = {(ch.article_id, ch.chunk_index): ch for ch in chunks}

    query_vecs = embed_texts([q_clean], api_key=key, model=model_name, task_type='RETRIEVAL_QUERY')
    if not query_vecs:
        return []
    q_vec = query_vecs[0]

    scored: list[tuple[float, ArticleChunk]] = []
    for ch in chunks:
        score = cosine_similarity(q_vec, ch.get_vector())
        if score >= min_score:
            scored.append((score, ch))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    results: list[dict[str, Any]] = []
    per_article_count: dict[int, int] = {}

    for score, ch in scored:
        if per_article_count.get(ch.article_id, 0) >= max_per_article:
            continue
        per_article_count[ch.article_id] = per_article_count.get(ch.article_id, 0) + 1

        snippet_parts = [ch.content.strip()]
        next_ch = chunk_by_key.get((ch.article_id, ch.chunk_index + 1))
        if next_ch and next_ch.heading == ch.heading and len(snippet_parts[0]) < 420:
            snippet_parts.append(next_ch.content.strip())
        snippet = '\n'.join(snippet_parts)
        if len(snippet) > 580:
            snippet = snippet[:580] + '…'

        results.append({
            'article_id': ch.article_id,
            'chunk_index': ch.chunk_index,
            'heading': ch.heading,
            'score': round(score, 4),
            'snippet': snippet,
        })
        if len(results) >= top_k:
            break
    return results
