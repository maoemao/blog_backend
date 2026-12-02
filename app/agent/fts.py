"""
SQLite 原生 FTS5 全文检索与 BM25 相关性排序模块（零额外依赖）。

为什么引入 FTS5？
- 传统的 SQLite `ILIKE '%关键词%'` 只能判断“包含/不包含”，无法区分标题命中与正文顺带提一次；
- SQLite 内置 FTS5 支持标准的 BM25 相关性打分（负值越小越相关），结合中英文轻分词即可零成本获得工业级 BM25 关键词检索路。
"""

import re
from typing import Any

from sqlalchemy import text

from app import db
from app.models.article import Article


def _tokenize_for_fts(raw: str) -> str:
    """
    轻量中英文混合分词预处理（无需安装 jieba）：
    - 英文/数字技术词（如 harness, http2, sse, bm25）整体保留为独立词元；
    - 中文连续片段按双字 bigram + 原词展开，让 SQLite 默认 unicode61 分词器也能对中文做 BM25 匹配。
    """
    if not raw:
        return ''
    tokens: list[str] = []
    # 提取英文技术词（长度 >= 2）
    for eng in re.findall(r'[A-Za-z0-9_+#.-]{2,}', raw.lower()):
        cleaned = re.sub(r'[^a-z0-9_]', '', eng)
        if len(cleaned) >= 2:
            tokens.append(cleaned)
    # 提取中文片段并切出 2 字词元（bigram）
    for zh in re.findall(r'[\u4e00-\u9fff]+', raw):
        if len(zh) <= 2:
            tokens.append(zh)
        else:
            for i in range(len(zh) - 1):
                tokens.append(zh[i:i + 2])
    return ' '.join(tokens)


def ensure_fts_table() -> bool:
    """幂等创建 articles_fts 虚表；若当前 SQLite 编译未启用 FTS5 则安全返回 False"""
    try:
        db.session.execute(text(
            'CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts '
            'USING fts5(article_id UNINDEXED, title, content)'
        ))
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        return False


def upsert_article_fts(article: Article) -> bool:
    """增量更新单篇文章的 FTS5 索引"""
    if not ensure_fts_table():
        return False
    try:
        db.session.execute(
            text('DELETE FROM articles_fts WHERE article_id = :aid'),
            {'aid': article.id},
        )
        db.session.execute(
            text('INSERT INTO articles_fts (article_id, title, content) VALUES (:aid, :title, :content)'),
            {
                'aid': article.id,
                'title': _tokenize_for_fts(article.title or ''),
                'content': _tokenize_for_fts((article.content or '')[:12000]),
            },
        )
        db.session.commit()
        return True
    except Exception:
        db.session.rollback()
        return False


def delete_article_fts(article_id: int) -> None:
    try:
        db.session.execute(
            text('DELETE FROM articles_fts WHERE article_id = :aid'),
            {'aid': article_id},
        )
        db.session.commit()
    except Exception:
        db.session.rollback()


def rebuild_fts_index() -> int:
    """全量重建 FTS5 索引（80~500 篇文章仅需几十毫秒）"""
    if not ensure_fts_table():
        return 0
    try:
        db.session.execute(text('DELETE FROM articles_fts'))
        articles = Article.query.all()
        for art in articles:
            db.session.execute(
                text('INSERT INTO articles_fts (article_id, title, content) VALUES (:aid, :title, :content)'),
                {
                    'aid': art.id,
                    'title': _tokenize_for_fts(art.title or ''),
                    'content': _tokenize_for_fts((art.content or '')[:12000]),
                },
            )
        db.session.commit()
        return len(articles)
    except Exception:
        db.session.rollback()
        return 0


def fts_bm25_search(
    query_text: str,
    allowed_article_ids: set[int] | None = None,
    limit: int = 15,
) -> list[dict[str, Any]]:
    """
    执行 SQLite FTS5 BM25 检索：
    - 标题权重设为 4.0，正文权重设为 1.0（bm25(articles_fts, 4.0, 1.0)）；
    - 自动检查 articles_fts 是否为空，若为空且主表有文章则自动懒加载建一次索引；
    - 返回 [{'article_id': id, 'bm25': score}, ...]（按相关性从高到低排序）。
    """
    tokens = _tokenize_for_fts(query_text or '').split()
    tokens = list(dict.fromkeys(tokens))[:8]
    if not tokens:
        return []

    if not ensure_fts_table():
        return []

    try:
        fts_count = db.session.execute(text('SELECT COUNT(*) FROM articles_fts')).scalar() or 0
        if fts_count == 0 and Article.query.count() > 0:
            rebuild_fts_index()

        # 使用 OR 匹配多个词元，由 BM25 自动把同时命中多个词且命中标题的文章排在最前面
        match_expr = ' OR '.join(f'"{t}"' for t in tokens)
        sql = (
            'SELECT article_id, bm25(articles_fts, 4.0, 1.0) AS rank_score '
            'FROM articles_fts '
            'WHERE articles_fts MATCH :q '
            'ORDER BY rank_score ASC '
            'LIMIT :lim'
        )
        rows = db.session.execute(
            text(sql),
            {'q': match_expr, 'lim': max(limit * 3, 50)},
        ).fetchall()

        results: list[dict[str, Any]] = []
        for row in rows:
            aid = int(row[0])
            if allowed_article_ids is not None and aid not in allowed_article_ids:
                continue
            # SQLite bm25 返回负值（越小越相关），取反转为正分便于理解与日志展示
            results.append({
                'article_id': aid,
                'bm25': round(abs(float(row[1] or 0.0)), 4),
            })
            if len(results) >= limit:
                break
        return results
    except Exception:
        db.session.rollback()
        return []
