import json
import re
from typing import Any, Callable

from app.agent.tools import ToolContext, run_tool
from app.agent.types import AssistantReply, TraceStep

# 单轮对话允许调用大模型的最大次数（步数预算硬上限）
MAX_MODEL_STEPS = 6
MAX_TOOLS_PER_STEP = 4

# 用于拦截“工具未成功保存偏好，但模型回复却声称已记住”的虚报校验
_CLAIM_SAVED_PREF_RE = re.compile(
    r'(已(?:经)?(?:为你|帮你)?(?:记住|保存|记录|设置|更新)(?:了)?(?:你的)?(?:偏好|默认)?|没问题[，,！! ]*我已(?:经)?记住)'
)
_NEGATED_SAVED_RE = re.compile(r'(未(?:能)?(?:成功)?(?:记住|保存|写入)|没有(?:成功)?(?:记住|保存|写入)|保存失败)')
# 用于拦截模型编造不存在的站内文章链接 #article/<id>
_ARTICLE_LINK_RE = re.compile(r'#article/(\d+)')


def return_tool_results(
    reply: AssistantReply,
    ctx: ToolContext,
    messages: list[dict[str, Any]],
    trace: list[TraceStep],
    on_trace: Callable[[TraceStep], None] | None = None,
):
    """批量执行本步模型请求的 tool_calls，将结果包装为 role='tool' 回填进 messages 并写入 trace"""
    calls = reply.tool_calls or []
    ids = {c.id for c in calls}
    if len(calls) > MAX_TOOLS_PER_STEP or len(ids) != len(calls):
        raise ValueError('单步工具请求过多或 ID 重复')

    for call in calls:
        result = run_tool(call, ctx)
        tool_msg = {
            'role': 'tool',
            'tool_call_id': call.id,
            'name': call.name,
            'content': json.dumps(result, ensure_ascii=False),
        }
        messages.append(tool_msg)

        step = TraceStep(
            node='tools',
            title=call.name,
            detail={
                'request': call.to_dict(),
                'result': result,
                'message': tool_msg,
            },
        )
        trace.append(step)
        if on_trace:
            on_trace(step)


def publish_reply(content: str | None, facts: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """
    发布校验门控（Output Guardrail）：
    - 拦截空白/过短无效回复，触发 graph 改写一次
    - 拦截“工具未成功保存偏好，但回复声称已记住/已保存”的虚报幻觉
    - 汇总本轮工具查到的站内参考文章列表，返回给前端展示
    """
    answer = (content or '').strip()
    if not answer:
        raise ValueError('回复内容为空，请结合本轮查到的信息给出清晰回答')

    saved_pref_ok = any(fact.get('kind') == 'preference' for fact in facts.values())
    if not saved_pref_ok and _CLAIM_SAVED_PREF_RE.search(answer) and not _NEGATED_SAVED_RE.search(answer):
        raise ValueError(
            '本轮并未成功写入偏好到 SQLite（remember_preference 未调用或执行失败），'
            '请勿声称“已记住/已保存”，应如实说明未保存的原因并引导用户重试。'
        )

    cited: list[dict[str, Any]] = []
    seen_ids: set[int] = set()
    known_ids: set[int] = set()
    for fact in facts.values():
        kind = fact.get('kind')
        if kind == 'articles':
            for art in fact.get('articles') or []:
                aid = art.get('id')
                if aid:
                    known_ids.add(int(aid))
                if aid and aid not in seen_ids and art.get('matched'):
                    seen_ids.add(aid)
                    cited.append({
                        'id': aid,
                        'title': art.get('title', ''),
                        'module': art.get('module', ''),
                        'url': art.get('url') or f'#article/{aid}',
                    })
            for ch in fact.get('chunks') or []:
                aid = ch.get('article_id')
                if aid:
                    known_ids.add(int(aid))
                if aid and aid not in seen_ids:
                    seen_ids.add(aid)
                    cited.append({
                        'id': aid,
                        'title': ch.get('title', ''),
                        'module': ch.get('module', ''),
                        'url': ch.get('url') or f'#article/{aid}',
                    })
        elif kind == 'article_detail':
            aid = fact.get('id')
            if aid:
                known_ids.add(int(aid))
            if aid and aid not in seen_ids:
                seen_ids.add(aid)
                cited.append({
                    'id': aid,
                    'title': fact.get('title', ''),
                    'module': fact.get('module', ''),
                    'url': fact.get('url') or f'#article/{aid}',
                })

    # 引用链接幻觉护栏：校验回复中出现的 #article/<id> 必须来自本轮真实查证结果
    claimed_ids = {int(m) for m in _ARTICLE_LINK_RE.findall(answer)}
    if claimed_ids:
        invalid_ids = sorted(claimed_ids - known_ids)
        if invalid_ids:
            raise ValueError(
                f'回复中引用了本轮未查证的站内文章链接 ID: {invalid_ids}。'
                '请只使用本轮 search_blog_articles / read_article 真实返回的文章链接，不要编造文章 ID。'
            )

    return {'answer': answer, 'cited_articles': cited}
