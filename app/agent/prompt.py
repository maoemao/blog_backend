import json
from app.agent.types import Preference

INSTRUCTIONS = """你是 Tony 个人博客的专属 Agent 助手。每一轮对话都会附带服务端从 SQLite 读出的用户检索偏好（defaultScope）。
请遵循以下工作规范：
1. 回答与博客文章、技术笔记、运维、架构或学习手册相关的问题时，先主动调用工具（list_modules / search_blog_articles / read_article）查证站内真实笔记。其中 search_blog_articles 已支持 Hybrid RAG（语义向量切片 + 关键词检索），会直接返回高相关正文片段 chunks 与命中文章列表，必要时再调 read_article 读完整上下文。
2. 优先顺序：本轮用户明确提到的模块 > 记忆里的 defaultScope > 全部模块（all）。
3. 回答站内相关文章数量时，以 search_blog_articles 返回的 total_matched 为准；列出或引用任何站内文章时，必须使用工具返回的 url 字段写成 Markdown 可点击链接，例如 [《文章标题》](#article/36)，禁止编造文章 ID、标题或链接。
4. 只有当用户明确提出“记住我的偏好 / 以后默认只看某模块 / 以后默认看全部”时，才调用 remember_preference 保存偏好；quote 必须传用户本轮原话。普通提问不要擅自修改长期偏好。
5. 如果只是日常打招呼或与站内笔记无关的通用问题，可以直接礼貌回答，无需强行调用工具。
6. 使用清晰、简洁、实用的中文回复。"""

INSTRUCTIONS_NO_BLOG = """你是 Tony 个人博客的专属 Agent 助手。
本轮用户已关闭「结合本站博客检索」开关（useBlogContext=false），请遵循以下规范：
1. 直接基于你的通用技术知识清晰、简洁地回答用户问题，不要调用 list_modules / search_blog_articles / read_article 等博客检索工具。
2. 只有当用户明确提出“记住我的偏好 / 以后默认只看某模块 / 以后默认看全部”时，才调用 remember_preference 保存偏好；quote 必须传用户本轮原话。
3. 使用清晰、简洁、实用的中文回复。"""


def initial_messages(
    question: str,
    preference: Preference | None,
    history: list[dict] | None = None,
    use_blog_context: bool = True,
) -> list[dict]:
    """
    组装进入第 1 次模型决策前的初始消息数组（不变的静态规则在前、动态记忆在后，利于 Prompt Cache）：
    - system[0]: 静态行为规范（按 use_blog_context 开关自动匹配）
    - system[1]: SQLite 持久化偏好与本轮开关状态
    - history  : 最近若干轮历史对话（最多 8 条，自动过滤失败轮次）
    - user     : 本轮用户原始提问
    """
    state_ctx = {
        'defaultScope': preference.scope if preference else 'all',
        'useBlogContext': bool(use_blog_context),
    }
    msgs: list[dict] = [
        {'role': 'system', 'content': INSTRUCTIONS if use_blog_context else INSTRUCTIONS_NO_BLOG},
        {'role': 'system', 'content': json.dumps(state_ctx, ensure_ascii=False)},
    ]

    if history:
        # 剔除最后一条与 question 相同的 user 消息避免重复
        trimmed = list(history)
        if trimmed and trimmed[-1].get('role') == 'user' and (trimmed[-1].get('content') or '').strip() == question.strip():
            trimmed = trimmed[:-1]

        # 过滤掉此前失败/报错的占位轮次（如超时提示），避免坏历史污染后续对话
        cleaned: list[dict] = []
        for item in trimmed[-8:]:
            role = item.get('role')
            content = (item.get('content') or '').strip()
            if role not in ('user', 'assistant') or not content:
                continue
            if role == 'assistant' and (
                content.startswith('本轮未能生成可发布的回答')
                or content.startswith('⚠️')
            ):
                if cleaned and cleaned[-1].get('role') == 'user':
                    cleaned.pop()
                continue
            cleaned.append({'role': role, 'content': content})
        msgs.extend(cleaned)

    msgs.append({'role': 'user', 'content': question})
    return msgs
