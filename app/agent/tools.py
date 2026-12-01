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
        '按关键词搜索站内博客文章，支持按模块名（module）过滤。返回准确命中总数 total_matched 以及命中文章的 id、title、module、url（#article/ID）和 description。',
        {
            'query': {'type': 'string', 'description': '搜索关键词（中文或英文），为空时返回该模块下最新文章'},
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


def _resolve_module_name(raw_scope: str) -> str:
    """将用户/模型传入的模块名（如 'agent'）模糊对齐到站内真实模块名（如 'Agent 学习手册'）"""
    scope = (raw_scope or '').strip()
    if not scope or scope.lower() in ('all', '全部', '全部模块'):
        return 'all'

    modules = _exec_list_modules()['modules']
    names = [m['name'] for m in modules]
    low = scope.lower()

    # 1. 精确匹配（忽略大小写）
    for name in names:
        if name.lower() == low:
            return name
    # 2. 包含匹配（如 'agent' -> 'Agent 学习手册'，或 'AI知识库' -> 'AI 知识库'）
    compact = re.sub(r'\s+', '', low)
    for name in names:
        name_low = name.lower()
        name_compact = re.sub(r'\s+', '', name_low)
        if low in name_low or compact in name_compact or name_compact in compact:
            return name
    return scope


def _exec_search_articles(query_text: str, module: str, limit: int = 15) -> dict[str, Any]:
    path_map = {r.article_id: r.source_path for r in ArticleSyncRecord.query.all()}
    mod_clean = _resolve_module_name(module)
    safe_limit = max(1, min(30, int(limit or 15)))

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
                return {
                    'kind': 'articles',
                    'query': query_text,
                    'module': mod_clean,
                    'matched': False,
                    'total_matched': 0,
                    'returned_count': 0,
                    'articles': [],
                }

    tokens = [t for t in re.findall(r'[\u4e00-\u9fff]{2,}|[A-Za-z0-9_+#.-]{2,}', query_text or '') if len(t) <= 32]
    tokens = list(dict.fromkeys(tokens))[:5]

    articles = []
    matched = False
    total_matched = 0
    if tokens:
        conds = []
        for tok in tokens:
            like = f'%{tok}%'
            conds.append(Article.title.ilike(like))
            conds.append(Article.content.ilike(like))
        filtered_q = q.filter(or_(*conds))
        total_matched = filtered_q.count()
        articles = filtered_q.order_by(Article.updated_at.desc()).limit(safe_limit).all()
        matched = total_matched > 0
    else:
        total_matched = q.count()
        articles = q.order_by(Article.updated_at.desc()).limit(safe_limit).all()
        matched = total_matched > 0

    if not articles:
        articles = q.order_by(Article.updated_at.desc()).limit(3).all()

    items = [
        {
            'id': a.id,
            'title': a.title,
            'module': _module_of_article(a, path_map),
            'url': f'#article/{a.id}',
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
        'total_matched': total_matched,
        'returned_count': len(items),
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
        'url': f'#article/{art.id}',
        'content': content,
    }


def _exec_remember_preference(scope: str, quote: str, ctx: ToolContext) -> dict[str, Any]:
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
    """工具参数白名单安检 + 执行 + 存入本轮 facts Map 并分配 ref 编号（f1, f2...）"""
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
