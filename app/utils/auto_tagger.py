import re

# 面向个人技术/AI 博客的轻量自动标签词典（零第三方依赖，可随时按需扩充）
# 结构：(标准标签名, 匹配关键词列表)
TAG_RULES: list[tuple[str, tuple[str, ...]]] = [
    ('Agent', ('agent', '智能体', 'subagent', '多智能体')),
    ('RAG', ('rag', '检索增强', 'hybrid rag', '混合检索', '召回', 'rrf')),
    ('Embedding', ('embedding', '向量', '余弦相似度', 'cosine', 'chunk', '切块', '切片')),
    ('Harness', ('harness', '护栏', 'guardrail', '输出校验', '步数预算')),
    ('Prompt', ('prompt', '提示词', 'system prompt', '上下文工程', 'context')),
    ('Tool Calling', ('function calling', 'tool call', '工具调用', 'functioncall', 'thought_signature')),
    ('Memory', ('长期记忆', 'memory', '记忆系统', '偏好持久化')),
    ('LLM', ('大模型', 'llm', 'gemini', 'transformer', 'token', '模型')),
    ('MCP', ('mcp', 'model context protocol')),
    ('SSE', ('sse', 'server-sent events', '流式', 'ag-ui', 'text/event-stream')),
    ('Flask', ('flask', 'gunicorn', 'wsgi', 'sqlalchemy', 'blueprint')),
    ('SQLite', ('sqlite', 'fts5', 'bm25', '数据库')),
    ('Nginx', ('nginx', '反向代理', 'proxy_buffering', 'cloudflare', 'https', 'http/2')),
    ('运维部署', ('vps', 'systemd', 'github actions', 'ci/cd', '部署', '排错', '运维', 'docker')),
    ('日志监控', ('日志', 'jsonl', 'logging', '可观测', 'trace', '执行记录')),
    ('前端', ('前端', 'html', 'css', 'javascript', '响应式', 'markdown', 'spa', '浏览器')),
    ('Python', ('python', 'pytest', 'venv')),
]


def extract_auto_tags(
    title: str,
    content: str,
    module_name: str | None = None,
    existing_tags: list[str] | None = None,
    max_tags: int = 4,
) -> list[str]:
    """
    根据文章标题、模块名与正文自动提取技术标签（最多 max_tags 个）：
    - 优先保留文章 Frontmatter 里手写的标签；
    - 标题命中 +3 分，模块名命中 +2 分，正文命中 +1 分（按命中词数累计），取得分最高的前若干个。
    """
    chosen: list[str] = []
    seen_lower: set[str] = set()

    for t in (existing_tags or []):
        clean = str(t).strip()
        if clean and clean.lower() not in seen_lower:
            chosen.append(clean[:30])
            seen_lower.add(clean.lower())

    if len(chosen) >= max_tags:
        return chosen[:max_tags]

    title_low = (title or '').lower()
    mod_low = (module_name or '').lower()
    body_low = (content or '')[:6000].lower()

    scored: list[tuple[int, str]] = []
    for tag_name, keywords in TAG_RULES:
        if tag_name.lower() in seen_lower:
            continue
        score = 0
        for kw in keywords:
            k = kw.lower()
            if k in title_low:
                score += 3
            if mod_low and k in mod_low:
                score += 2
            if k in body_low:
                # 英文短词（如 rag/mcp/sse）用词边界避免误匹配普通单词子串
                if re.fullmatch(r'[a-z0-9]+', k) and len(k) <= 4:
                    if re.search(rf'(?<![a-z0-9]){re.escape(k)}(?![a-z0-9])', body_low):
                        score += 1
                else:
                    score += 1
        if score > 0:
            scored.append((score, tag_name))

    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    for _, tag_name in scored:
        if len(chosen) >= max_tags:
            break
        chosen.append(tag_name)
        seen_lower.add(tag_name.lower())

    return chosen
