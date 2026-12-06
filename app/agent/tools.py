"""
博客 Agent 工具集与安检网关（Tools + Schema Validation + Hybrid RAG）。

本模块提供 4 个注册给大模型的工具：
1. list_modules         ：列出站内全部专栏模块及文章篇数
2. search_blog_articles ：核心搜索工具（Hybrid RAG = SQLite 关键词路 + 向量语义路 + RRF 融合排序）
3. read_article         ：按 article_id 读取单篇文章前 2000 字正文（两阶段深读）
4. remember_preference  ：将用户明确表达的默认检索偏好持久化到 SQLite
"""

import re
import time
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import or_

from app import db
from app.agent.fts import fts_bm25_search
from app.agent.memory import BlogMemory
from app.agent.rag import get_embedding_model, vector_search_chunks
from app.agent.types import ToolCall
from app.models.article import Article, _extract_description
from app.models.article_sync import ArticleSyncRecord
from app.models.category import Category


def _define_tool(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    """统一构造标准 JSON Schema 工具声明（发送给 Gemini 前会自动移除 additionalProperties）"""
    return {
        'type': 'function',
        'function': {
            'name': name,
            'description': description,
            'parameters': {
                'type': 'object',
                'properties': properties,
                'required': required if required is not None else list(properties.keys()),
                'additionalProperties': False,
            },
        },
    }


TOOL_SPECS: list[dict[str, Any]] = [
    _define_tool(
        'list_modules',
        '列出博客中所有专栏模块名称以及每个模块包含的文章篇数。',
        {},
        required=[],
    ),
    _define_tool(
        'search_blog_articles',
        '使用 Hybrid RAG（向量语义检索 + 关键词精确匹配）搜索站内博客，支持按模块名（module）过滤。返回检索模式 mode、关键词准确命中总数 total_matched、高相似度正文切片 chunks 及命中文章列表（均含 #article/ID 链接）。',
        {
            'query': {'type': 'string', 'description': '自然语言问题或关键词（中文或英文），为空时返回该模块下最新文章'},
            'module': {'type': 'string', 'description': '可选模块/分类名，例如 "博客搭建"、"AI聊天模块"、"Agent 学习手册"；省略或填 "all" 表示检索全部'},
            'limit': {'type': 'integer', 'description': '可选，最多返回多少篇文章详情，默认 15，最大 30'},
        },
        required=['query'],
    ),
    _define_tool(
        'read_article',
        '根据 article_id 读取某篇博客文章的详细正文摘录（最多 2000 字），用于回答技术细节问题。',
        {
            'article_id': {'type': 'integer', 'description': '文章 ID（来自 search_blog_articles 返回结果）'},
        },
        required=['article_id'],
    ),
    _define_tool(
        'remember_preference',
        '当用户明确要求“以后默认只看/查某个模块”或“以后默认看全部”时，将默认模块偏好持久化到 SQLite。',
        {
            'scope': {'type': 'string', 'description': '模块名，或 "all" 表示全部模块'},
            'quote': {'type': 'string', 'description': '触发保存的用户本轮原话'},
        },
        required=['scope', 'quote'],
    ),
]


@dataclass
class ToolContext:
    """单轮对话期间传递给所有工具的共享上下文（类似前端请求上下文 + 事实账本）"""
    user_id: int
    question: str
    memory: BlogMemory
    # facts 账本：记录本轮所有成功执行的工具结果（f1, f2...），供 publish_reply 做防幻觉校验与提取引用文章
    facts: dict[str, dict[str, Any]] = field(default_factory=dict)
    use_blog_context: bool = True


def _module_of_article(art: Article, path_map: dict[int, str]) -> str:
    """推断文章所属模块名：优先取 docs/blog/<模块名>/ 子目录，其次取文章分类名"""
    sp = path_map.get(art.id, '')
    if sp.startswith('docs/blog/'):
        parts = [p for p in sp[len('docs/blog/'):].split('/') if p]
        if len(parts) >= 2:
            return parts[0]
    return art.category.name if art.category else '其他文章'


def _exec_list_modules() -> dict[str, Any]:
    """统计全站各专栏模块的文章篇数，按篇数降序返回"""
    path_map = {r.article_id: r.source_path for r in ArticleSyncRecord.query.all()}
    counts: dict[str, int] = {}
    for art in Article.query.all():
        mod = _module_of_article(art, path_map)
        counts[mod] = counts.get(mod, 0) + 1
    modules = [{'name': k, 'count': v} for k, v in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]
    return {'kind': 'modules', 'modules': modules, 'total_modules': len(modules)}


def _resolve_module_name(raw_scope: str) -> str:
    """
    模块名模糊对齐：
    解决用户或模型传入简写（如 'agent'、'AI知识库'）与站内真实模块名（'Agent 学习手册'、'AI 知识库'）不一致的问题。
    """
    scope = (raw_scope or '').strip()
    if not scope or scope.lower() in ('all', '全部', '全部模块'):
        return 'all'

    modules = _exec_list_modules()['modules']
    names = [m['name'] for m in modules]
    low = scope.lower()

    # 1. 忽略大小写精确匹配
    for name in names:
        if name.lower() == low:
            return name
    # 2. 忽略空格做包含匹配（如 'agent' -> 'Agent 学习手册'）
    compact = re.sub(r'\s+', '', low)
    for name in names:
        name_low = name.lower()
        name_compact = re.sub(r'\s+', '', name_low)
        if low in name_low or compact in name_compact or name_compact in compact:
            return name
    return scope


def _exec_search_articles(query_text: str, module: str, limit: int = 15) -> dict[str, Any]:
    """
    Hybrid RAG 混合检索核心实现（精读重点）：

    阶段 0：按模块名缩小检索范围（同时生成 allowed_ids 给向量检索路做范围过滤）；
    阶段 1（关键词路）：SQLite ILIKE 精确匹配，拿到准确的 total_matched 篇数与字面命中排序；
    阶段 2（语义向量路）：调用 vector_search_chunks 算余弦相似度，捞出高分正文切片（未建索引或异常时自动降级）；
    阶段 3（RRF 融合排序）：用倒数排名融合公式 1/(60+rank_kw) + 1/(60+rank_vec) 合并双路文章，
           输出统一结构（含 mode、total_matched、高分切片 chunks、带 #article/ID 链接的文章列表）。
    """
    path_map = {r.article_id: r.source_path for r in ArticleSyncRecord.query.all()}
    mod_clean = _resolve_module_name(module)
    safe_limit = max(1, min(30, int(limit or 15)))

    # ===== 阶段 0：按模块缩小候选文章范围 =====
    q = Article.query
    allowed_ids: set[int] | None = None
    if mod_clean and mod_clean.lower() != 'all':
        cat = Category.query.filter_by(name=mod_clean).first()
        if cat:
            q = q.filter(Article.category_id == cat.id)
        else:
            # 分类表没找到时，按 GitHub 同步路径子目录名兜底过滤
            matched_ids = [aid for aid, sp in path_map.items() if f'/{mod_clean}/' in f'/{sp}']
            if matched_ids:
                q = q.filter(Article.id.in_(matched_ids))
            else:
                return {
                    'kind': 'articles',
                    'mode': 'keyword_fallback',
                    'query': query_text,
                    'module': mod_clean,
                    'matched': False,
                    'total_matched': 0,
                    'keyword_total_matched': 0,
                    'returned_count': 0,
                    'chunks': [],
                    'articles': [],
                }
        # 记录允许检索的文章 ID 集合，透传给语义向量路做同范围过滤
        allowed_ids = {row[0] for row in q.with_entities(Article.id).all()}

    # ===== 阶段 1：关键词精确检索路（SQLite FTS5 BM25 标题加权排序 + ILIKE 准确计数 total_matched） =====
    t_total = time.perf_counter()
    t_kw = time.perf_counter()
    tokens = [t for t in re.findall(r'[\u4e00-\u9fff]{2,}|[A-Za-z0-9_+#.-]{2,}', query_text or '') if len(t) <= 32]
    tokens = list(dict.fromkeys(tokens))[:5]

    kw_articles: list[Article] = []
    bm25_scores: dict[int, float] = {}
    keyword_matched = False
    total_matched = 0
    if tokens:
        conds = []
        for tok in tokens:
            like = f'%{tok}%'
            conds.append(Article.title.ilike(like))
            conds.append(Article.content.ilike(like))
        filtered_q = q.filter(or_(*conds))
        total_matched = filtered_q.count()
        ilike_articles = filtered_q.order_by(Article.updated_at.desc()).limit(safe_limit).all()

        # 优先使用 SQLite FTS5 BM25 相关性排序（标题权重 4.0，正文权重 1.0）
        fts_hits = fts_bm25_search(query_text=query_text, allowed_article_ids=allowed_ids, limit=safe_limit)
        if fts_hits:
            fts_ids = [h['article_id'] for h in fts_hits]
            bm25_scores = {h['article_id']: h['bm25'] for h in fts_hits}
            fetched = {a.id: a for a in Article.query.filter(Article.id.in_(fts_ids)).all()}
            kw_articles = [fetched[aid] for aid in fts_ids if aid in fetched]
            seen_kw = {a.id for a in kw_articles}
            for a in ilike_articles:
                if a.id not in seen_kw:
                    kw_articles.append(a)
            kw_articles = kw_articles[:safe_limit]
            total_matched = max(total_matched, len(fts_hits))
        else:
            kw_articles = ilike_articles
        keyword_matched = total_matched > 0
    else:
        total_matched = q.count()
        kw_articles = q.order_by(Article.updated_at.desc()).limit(safe_limit).all()
        keyword_matched = total_matched > 0

    keyword_ms = int((time.perf_counter() - t_kw) * 1000)

    # ===== 阶段 2：向量语义检索路（Hybrid RAG，失败时自动静默降级） =====
    t_vec = time.perf_counter()
    vec_chunks_raw: list[dict[str, Any]] = []
    rag_error: str | None = None
    embedding_model = get_embedding_model()
    if (query_text or '').strip():
        try:
            vec_chunks_raw = vector_search_chunks(
                query_text=query_text,
                allowed_article_ids=allowed_ids,
                top_k=8,
            )
        except Exception as exc:
            # 向量路异常绝不阻断对话，记录提示后降级为纯关键词检索
            rag_error = str(exc)[:160]
    vector_ms = int((time.perf_counter() - t_vec) * 1000)

    # ===== 阶段 3：RRF（Reciprocal Rank Fusion）双路融合排序 =====
    t_rrf = time.perf_counter()
    # 先把两路涉及的文章对象汇总到 article_map，避免循环内 N+1 查库
    article_map: dict[int, Article] = {a.id: a for a in kw_articles}
    vec_article_ids = [c['article_id'] for c in vec_chunks_raw if c['article_id'] not in article_map]
    if vec_article_ids:
        for art in Article.query.filter(Article.id.in_(set(vec_article_ids))).all():
            article_map[art.id] = art

    rrf_scores: dict[int, float] = {}
    matched_by: dict[int, list[str]] = {}
    best_vec_score: dict[int, float] = {}

    # 3.1 累加关键词路的倒数排名分：1 / (60 + rank)
    for rank, art in enumerate(kw_articles, 1):
        rrf_scores[art.id] = rrf_scores.get(art.id, 0.0) + 1.0 / (60 + rank)
        matched_by.setdefault(art.id, []).append('keyword')

    # 3.2 累加向量语义路的倒数排名分（同一篇文章命中多个切片时，文章级排名只计最高分那次）
    seen_vec_art: set[int] = set()
    vec_rank = 0
    for ch in vec_chunks_raw:
        aid = ch['article_id']
        if aid not in article_map:
            continue
        if aid not in best_vec_score or ch['score'] > best_vec_score[aid]:
            best_vec_score[aid] = ch['score']
        if aid not in seen_vec_art:
            seen_vec_art.add(aid)
            vec_rank += 1
            rrf_scores[aid] = rrf_scores.get(aid, 0.0) + 1.0 / (60 + vec_rank)
            matched_by.setdefault(aid, []).append('vector')

    has_vector_hits = bool(seen_vec_art)
    mode = 'hybrid' if has_vector_hits else 'keyword_fallback'
    overall_matched = keyword_matched or has_vector_hits

    # 3.3 按 RRF 融合分降序排列最终文章；若双路都没命中，兜底返回最新 3 篇供大模型了解博客主题
    if rrf_scores:
        ordered_ids = sorted(rrf_scores.keys(), key=lambda aid: (-rrf_scores[aid], -best_vec_score.get(aid, 0.0)))[:safe_limit]
        final_articles = [article_map[aid] for aid in ordered_ids if aid in article_map]
    else:
        final_articles = q.order_by(Article.updated_at.desc()).limit(3).all()

    items = []
    for a in final_articles:
        entry: dict[str, Any] = {
            'id': a.id,
            'title': a.title,
            'module': _module_of_article(a, path_map),
            'url': f'#article/{a.id}',
            'description': _extract_description(a.content),
            'matched': overall_matched and (a.id in matched_by),
        }
        if a.id in matched_by:
            entry['matched_by'] = matched_by[a.id]
        if a.id in best_vec_score:
            entry['score'] = best_vec_score[a.id]
        if a.id in bm25_scores:
            entry['bm25'] = bm25_scores[a.id]
        items.append(entry)

    # 返回前 5 条高相关正文切片，让大模型直接读到文章后半段的技术细节，不必每篇都调 read_article
    chunks_out = []
    for ch in vec_chunks_raw[:5]:
        art = article_map.get(ch['article_id'])
        if not art:
            continue
        chunks_out.append({
            'article_id': art.id,
            'title': art.title,
            'module': _module_of_article(art, path_map),
            'heading': ch['heading'],
            'url': f'#article/{art.id}',
            'score': ch['score'],
            'snippet': ch['snippet'],
        })

    rrf_ms = int((time.perf_counter() - t_rrf) * 1000)
    total_ms = int((time.perf_counter() - t_total) * 1000)
    result: dict[str, Any] = {
        'kind': 'articles',
        'mode': mode,
        'query': query_text,
        'module': mod_clean or 'all',
        'matched': overall_matched,
        'total_matched': total_matched if keyword_matched else len(seen_vec_art),
        'keyword_total_matched': total_matched,
        'returned_count': len(items),
        'diagnostics': {
            'mode': mode,
            'embedding_model': embedding_model,
            'vector_used': has_vector_hits,
            'vector_chunks_hit': len(vec_chunks_raw),
            'vector_articles_hit': len(seen_vec_art),
            'keyword_articles_hit': len(kw_articles),
            'keyword_total_matched': total_matched,
            'keyword_tokens': tokens,
            'final_articles_count': len(items),
            'final_chunks_count': len(chunks_out),
            'keyword_ms': keyword_ms,
            'vector_ms': vector_ms,
            'rrf_ms': rrf_ms,
            'total_ms': total_ms,
            'fallback_reason': rag_error,
        },
        'chunks': chunks_out,
        'articles': items,
    }
    if rag_error:
        result['rag_note'] = f'向量检索已自动降级为关键词检索：{rag_error}'
    return result


def _exec_read_article(article_id: int) -> dict[str, Any]:
    """第二阶段按需深读：读取单篇文章前 2000 字正文并附带 #article/ID 链接"""
    art = db.session.get(Article, article_id)
    if not art:
        raise ValueError(f'未找到 ID 为 {article_id} 的文章')
    path_map = {r.article_id: r.source_path for r in ArticleSyncRecord.query.all()}
    content = (art.content or '').strip()
    if len(content) > 2000:
        content = content[:2000] + '\n...(已截断)'
    return {
        'kind': 'article_detail',
        'id': art.id,
        'title': art.title,
        'module': _module_of_article(art, path_map),
        'url': f'#article/{art.id}',
        'content': content,
    }


def _exec_remember_preference(scope: str, quote: str, ctx: ToolContext) -> dict[str, Any]:
    """
    保存用户的长期检索偏好到 SQLite（带意图安检 + 模块名对齐）：
    - 仅在用户本轮原话确实包含记忆/偏好指令时才允许写入，防止模型擅自改写长期记忆；
    - 自动将 'agent' 等简写对齐为站内真实模块名（如 'Agent 学习手册'）。
    """
    scope_clean = (scope or '').strip()
    if not scope_clean:
        raise ValueError('scope 不能为空')
    if not re.search(r'(以后|今后|默认|只看|只查|记住|记下|保存|偏好|设为)', ctx.question or ''):
        raise ValueError('仅在用户明确提出修改长期默认偏好时才可保存（如“记住我的偏好”或“以后默认只看 AI 知识库”）')
    resolved_scope = _resolve_module_name(scope_clean)
    pref = ctx.memory.save(ctx.user_id, resolved_scope, ctx.question)
    return {
        'kind': 'preference',
        'requested_scope': scope_clean,
        'resolved_scope': resolved_scope,
        'preference': pref.to_dict(),
    }


def run_tool(call: ToolCall, ctx: ToolContext) -> dict[str, Any]:
    """
    工具执行总网关（白名单安检 + 参数提示 + 事实入账）：
    1. 检查 use_blog_context 开关，关闭时拦截博客检索工具误调；
    2. 按 TOOL_SPECS 做严格参数白名单校验，报错时附带合法参数列表提示，避免模型多轮盲猜；
    3. 执行成功后把结果记入 ctx.facts（编号 f1, f2...），供 Harness 输出门控核对。
    """
    try:
        if not ctx.use_blog_context and call.name != 'remember_preference':
            raise ValueError('本轮已关闭站内博客检索，请直接基于通用知识回答，无需调用博客检索工具')

        spec = next((t for t in TOOL_SPECS if t['function']['name'] == call.name), None)
        if not spec:
            raise ValueError(f'工具未注册: {call.name}')

        args = call.arguments or {}
        if not isinstance(args, dict):
            raise ValueError('工具参数必须是 JSON 对象')

        allowed_keys = set(spec['function']['parameters']['properties'].keys())
        required_keys = set(spec['function']['parameters'].get('required', []))
        extra = set(args.keys()) - allowed_keys
        missing = required_keys - set(args.keys())
        schema_hint = ', '.join(
            f'{k}(必填)' if k in required_keys else f'{k}(可选)'
            for k in sorted(allowed_keys)
        ) or '无参数'
        if extra:
            raise ValueError(f'不允许的额外参数: {", ".join(sorted(extra))}（合法参数: {schema_hint}）')
        if missing:
            raise ValueError(f'缺少必填参数: {", ".join(sorted(missing))}（合法参数: {schema_hint}）')

        if call.name == 'list_modules':
            fact = _exec_list_modules()
        elif call.name == 'search_blog_articles':
            # 未显式传 module 时，自动沿用 SQLite 中保存的用户默认偏好（否则查 all）
            default_scope = args.get('module')
            if not default_scope:
                saved_pref = ctx.memory.read(ctx.user_id)
                default_scope = saved_pref.scope if saved_pref else 'all'
            req_limit = args.get('limit', 15)
            fact = _exec_search_articles(str(args.get('query', '')), str(default_scope), limit=int(req_limit))
        elif call.name == 'read_article':
            fact = _exec_read_article(int(args['article_id']))
        elif call.name == 'remember_preference':
            fact = _exec_remember_preference(str(args['scope']), str(args['quote']), ctx)
        else:
            raise ValueError(f'工具未注册: {call.name}')

        ref = f'f{len(ctx.facts) + 1}'
        ctx.facts[ref] = fact
        return {'ok': True, 'ref': ref, **fact}
    except Exception as exc:
        return {'ok': False, 'error': str(exc)}
