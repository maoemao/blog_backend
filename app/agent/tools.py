import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import or_

from app import db
from app.agent.memory import BlogMemory
from app.agent.types import ToolCall
from app.models.article import Article, _extract_description
from app.models.article_sync import ArticleSyncRecord
from app.models.category import Category


def _define_tool(name: str, description: str, properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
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
        '按关键词搜索站内博客文章，支持按模块名（module）过滤。返回命中文章的 id、title、module 和 description。',
        {
            'query': {'type': 'string', 'description': '搜索关键词（中文或英文），为空时返回该模块下最新文章'},
            'module': {'type': 'string', 'description': '可选模块/分类名，例如 "博客搭建"、"AI聊天模块"、"Agent 学习手册"；查全部填 "all"'},
        },
        required=['query', 'module'],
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
    user_id: int
    question: str
    memory: BlogMemory
    facts: dict[str, dict[str, Any]] = field(default_factory=dict)
    use_blog_context: bool = True


def _module_of_article(art: Article, path_map: dict[int, str]) -> str:
    sp = path_map.get(art.id, '')
    if sp.startswith('docs/blog/'):
        parts = [p for p in sp[len('docs/blog/'):].split('/') if p]
        if len(parts) >= 2:
            return parts[0]
    return art.category.name if art.category else '其他文章'


def _exec_list_modules() -> dict[str, Any]:
    path_map = {r.article_id: r.source_path for r in ArticleSyncRecord.query.all()}
    counts: dict[str, int] = {}
    for art in Article.query.all():
        mod = _module_of_article(art, path_map)
        counts[mod] = counts.get(mod, 0) + 1
    modules = [{'name': k, 'count': v} for k, v in sorted(counts.items(), key=lambda x: (-x[1], x[0]))]
    return {'kind': 'modules', 'modules': modules, 'total_modules': len(modules)}


def _exec_search_articles(query_text: str, module: str, limit: int = 5) -> dict[str, Any]:
    path_map = {r.article_id: r.source_path for r in ArticleSyncRecord.query.all()}
    mod_clean = (module or 'all').strip()

    q = Article.query
    if mod_clean and mod_clean.lower() != 'all':
        cat = Category.query.filter_by(name=mod_clean).first()
        if cat:
            q = q.filter(Article.category_id == cat.id)
        else:
            # 按同步路径子目录名兜底过滤
            matched_ids = [aid for aid, sp in path_map.items() if f'/{mod_clean}/' in f'/{sp}']
            if matched_ids:
                q = q.filter(Article.id.in_(matched_ids))
            else:
                return {'kind': 'articles', 'query': query_text, 'module': mod_clean, 'matched': False, 'articles': []}

    tokens = [t for t in re.findall(r'[\u4e00-\u9fff]{2,}|[A-Za-z0-9_+#.-]{2,}', query_text or '') if len(t) <= 32]
    tokens = list(dict.fromkeys(tokens))[:5]

    articles = []
    matched = False
    if tokens:
        conds = []
        for tok in tokens:
            like = f'%{tok}%'
            conds.append(Article.title.ilike(like))
            conds.append(Article.content.ilike(like))
        articles = q.filter(or_(*conds)).order_by(Article.updated_at.desc()).limit(limit).all()
        matched = bool(articles)

    if not articles:
        articles = q.order_by(Article.updated_at.desc()).limit(3).all()

    items = [
        {
            'id': a.id,
            'title': a.title,
            'module': _module_of_article(a, path_map),
            'description': _extract_description(a.content),
            'matched': matched,
        }
        for a in articles
    ]
    return {
        'kind': 'articles',
        'query': query_text,
        'module': mod_clean or 'all',
        'matched': matched,
        'articles': items,
    }


def _exec_read_article(article_id: int) -> dict[str, Any]:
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
        'content': content,
    }


def _exec_remember_preference(scope: str, quote: str, ctx: ToolContext) -> dict[str, Any]:
    scope_clean = (scope or '').strip()
    if not scope_clean:
        raise ValueError('scope 不能为空')
    if not re.search(r'(以后|今后|默认|只看|只查)', ctx.question or ''):
        raise ValueError('仅在用户明确提出修改长期默认偏好时才可保存（如“以后默认只看 AI 知识库”）')
    pref = ctx.memory.save(ctx.user_id, scope_clean, ctx.question)
    return {'kind': 'preference', 'preference': pref.to_dict()}


def run_tool(call: ToolCall, ctx: ToolContext) -> dict[str, Any]:
    """工具参数白名单安检 + 执行 + 存入本轮 facts Map 并分配 ref 编号（f1, f2...）"""
    try:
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
        if extra:
            raise ValueError(f'不允许的额外参数: {", ".join(sorted(extra))}')
        if missing:
            raise ValueError(f'缺少必填参数: {", ".join(sorted(missing))}')

        if call.name == 'list_modules':
            fact = _exec_list_modules()
        elif call.name == 'search_blog_articles':
            fact = _exec_search_articles(str(args.get('query', '')), str(args.get('module', 'all')))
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
