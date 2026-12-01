import hashlib
import json
import math
import os
import re
import ssl
from datetime import datetime
from typing import Any

from flask import current_app

from app import db
from app.agent.model import GEMINI_API_HOST, _IPv4HTTPSConnection
from app.models.article import Article
from app.models.article_chunk import ArticleChunk

DEFAULT_EMBEDDING_MODEL = 'gemini-embedding-001'
DEFAULT_EMBEDDING_DIM = 768
CHUNK_SIZE = 550
CHUNK_OVERLAP = 80
EMBED_BATCH_SIZE = 32


def get_embedding_model() -> str:
    try:
        cfg_val = current_app.config.get('GEMINI_EMBEDDING_MODEL')
    except RuntimeError:
        cfg_val = None
    return (cfg_val or os.environ.get('GEMINI_EMBEDDING_MODEL') or DEFAULT_EMBEDDING_MODEL).strip()


def get_api_key() -> str:
    try:
        cfg_val = current_app.config.get('GEMINI_API_KEY')
    except RuntimeError:
        cfg_val = None
    return (cfg_val or os.environ.get('GEMINI_API_KEY') or '').strip()


def _article_content_hash(title: str, content: str) -> str:
    payload = f'{(title or "").strip()}\n{(content or "").strip()}'
    return hashlib.sha256(payload.encode('utf-8')).hexdigest()


def normalize_vector(vec: list[float]) -> list[float]:
    """L2 归一化：归一化后两向量余弦相似度等价于点积，查询阶段更快"""
    norm = math.sqrt(sum(float(x) * float(x) for x in vec))
    if norm <= 1e-12:
        return [0.0 for _ in vec]
    return [round(float(x) / norm, 6) for x in vec]


def cosine_similarity(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    return sum(x * y for x, y in zip(a, b))


def _split_long_block(text: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """对超长段落按自然段落/滑窗切分，保留 overlap 避免语义断层"""
    clean = (text or '').strip()
    if not clean:
        return []
    if len(clean) <= chunk_size:
        return [clean]

    paragraphs = [p.strip() for p in re.split(r'\n{2,}', clean) if p.strip()]
    chunks: list[str] = []
    buf = ''

    for para in paragraphs:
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

        candidate = f'{buf}\n\n{para}' if buf else para
        if len(candidate) <= chunk_size:
            buf = candidate
        else:
            if buf:
                chunks.append(buf)
            tail = buf[-overlap:].strip() if (buf and overlap > 0) else ''
            buf = f'{tail}\n\n{para}'.strip() if (tail and len(tail) + len(para) + 2 <= chunk_size) else para

    if buf:
        chunks.append(buf)
    return chunks


def chunk_markdown(title: str, content: str, chunk_size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[dict[str, str]]:
    """
    Markdown 标题感知切块器：
    1. 按 # / ## / ### 标题划分逻辑小节，保留章节标题上下文；
    2. 超长小节再按段落 + overlap 切分；
    3. 返回 [{'heading': ..., 'content': ...}, ...]。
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
    通过强制 IPv4 的标准库 HTTPSConnection 调用 Gemini batchEmbedContents REST 接口，
    零第三方依赖，返回 L2 归一化后的向量列表。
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
            if resp.status != 200:
                raise RuntimeError(f'Gemini Embedding 请求失败 (HTTP {resp.status}): {raw[:240]}')
            data = json.loads(raw)
        except OSError as exc:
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
    return ArticleChunk.query.filter_by(article_id=article_id).delete()


def index_article(
    article: Article,
    api_key: str,
    model: str | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """对单篇文章做增量切块与向量索引；内容未变化时自动跳过"""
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

    embed_inputs = [
        f"标题：{article.title}\n章节：{c['heading']}\n内容：{c['content']}"
        for c in chunks
    ]
    vectors = embed_texts(embed_inputs, api_key=api_key, model=model_name, task_type='RETRIEVAL_DOCUMENT')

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
) -> dict[str, Any]:
    """遍历全站文章，按需增量或全量重建 RAG 向量索引"""
    model_name = (model or get_embedding_model()).strip()
    articles = Article.query.order_by(Article.id.asc()).all()

    indexed = 0
    skipped = 0
    failed = 0
    total_chunks = 0
    errors: list[dict[str, Any]] = []

    for art in articles:
        try:
            res = index_article(art, api_key=api_key, model=model_name, force=force)
            if res['action'] == 'indexed':
                indexed += 1
            else:
                skipped += 1
            total_chunks += res['chunks']
        except Exception as exc:
            db.session.rollback()
            failed += 1
            errors.append({'article_id': art.id, 'title': art.title, 'error': str(exc)[:160]})

    return {
        'model': model_name,
        'total_articles': len(articles),
        'indexed': indexed,
        'skipped': skipped,
        'failed': failed,
        'total_chunks': total_chunks,
        'errors': errors[:5],
    }


def get_rag_stats() -> dict[str, Any]:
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
    api_key: str | None = None,
    model: str | None = None,
) -> list[dict[str, Any]]:
    """
    对已索引的 ArticleChunk 做语义向量相似度召回：
    返回按余弦相似度降序排列的 Top-K 切片。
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
    for score, ch in scored[:top_k]:
        snippet = ch.content.strip()
        if len(snippet) > 360:
            snippet = snippet[:360] + '…'
        results.append({
            'article_id': ch.article_id,
            'chunk_index': ch.chunk_index,
            'heading': ch.heading,
            'score': round(score, 4),
            'snippet': snippet,
        })
    return results
