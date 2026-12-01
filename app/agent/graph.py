from typing import Any, Callable, Generator

from app.agent.harness import MAX_MODEL_STEPS, publish_reply, return_tool_results
from app.agent.memory import BlogMemory
from app.agent.prompt import initial_messages
from app.agent.tools import TOOL_SPECS, ToolContext
from app.agent.types import AssistantReply, TraceStep, TurnResult


def iter_turn(
    model: Any,
    memory: BlogMemory,
    user_id: int,
    question: str,
    history: list[dict[str, Any]] | None = None,
    use_blog_context: bool = True,
) -> Generator[TraceStep, None, TurnResult]:
    """
    流式状态机与主循环（对标 chat_agent_learning 的 Graph + Loop 架构）：
    每完成一个节点（memory / model / tools / publish / done / stop），立即 yield TraceStep，
    最终 return 完整的 TurnResult。全程单线程，与 Flask/SQLite 会话完全安全兼容。
    """
    trace: list[TraceStep] = []
    ctx = ToolContext(
        user_id=user_id,
        question=question,
        memory=memory,
        use_blog_context=use_blog_context,
    )

    active_tools = TOOL_SPECS if use_blog_context else [
        t for t in TOOL_SPECS if t['function']['name'] == 'remember_preference'
    ]

    messages: list[dict[str, Any]] = []
    reply = AssistantReply()
    node = 'memory'
    steps = 0
    retried = False

    try:
        while True:
            if node == 'memory':
                saved_pref = memory.read(user_id)
                messages = initial_messages(
                    question=question,
                    preference=saved_pref,
                    history=history,
                    use_blog_context=use_blog_context,
                )
                step = TraceStep(
                    node='memory',
                    title='读取默认检索偏好',
                    detail={
                        'saved': saved_pref.to_dict() if saved_pref else None,
                        'messages': list(messages),
                    },
                )
                trace.append(step)
                yield step
                node = 'model'

            elif node == 'model':
                if steps >= MAX_MODEL_STEPS:
                    raise RuntimeError(f'达到模型调用上限（{MAX_MODEL_STEPS} 次）')
                steps += 1

                input_snapshot = list(messages)
                reply = model.next(messages, active_tools)
                step = TraceStep(
                    node='model',
                    title=f'第 {steps} 次模型决策',
                    detail={
                        'output': reply.to_dict(),
                        'input': {
                            'messages': input_snapshot,
                            'tools': [t['function']['name'] for t in active_tools],
                        },
                    },
                )
                trace.append(step)
                yield step

                messages.append(reply.to_dict())
                node = 'tools' if reply.tool_calls else 'publish'

            elif node == 'tools':
                step_buf: list[TraceStep] = []
                return_tool_results(reply, ctx, messages, trace, on_trace=step_buf.append)
                for tool_step in step_buf:
                    yield tool_step
                node = 'model'

            elif node == 'publish':
                try:
                    published = publish_reply(reply.content, ctx.facts)
                    pub_step = TraceStep(
                        node='publish',
                        title='回复通过校验',
                        detail={
                            'draft': reply.content,
                            **published,
                        },
                    )
                    trace.append(pub_step)
                    yield pub_step

                    latest_pref = memory.read(user_id)
                    done_step = TraceStep(
                        node='done',
                        title='返回给用户',
                        detail={
                            'status': 'ok',
                            'steps': steps,
                            'cited_articles': published['cited_articles'],
                            'memory': latest_pref.to_dict() if latest_pref else None,
                        },
                    )
                    trace.append(done_step)
                    yield done_step

                    return TurnResult(
                        status='ok',
                        answer=published['answer'],
                        steps=steps,
                        trace=trace,
                        memory=latest_pref,
                        cited_articles=published['cited_articles'],
                    )
                except Exception as exc:
                    feedback = str(exc)
                    rej_step = TraceStep(
                        node='publish',
                        title='回复被拒，触发改写',
                        detail={'draft': reply.content, 'feedback': feedback},
                    )
                    trace.append(rej_step)
                    yield rej_step
                    if retried:
                        raise RuntimeError(f'改写后仍未通过校验：{feedback}') from exc
                    retried = True
                    messages.append({'role': 'user', 'content': f'发布校验反馈：{feedback}'})
                    node = 'model'

    except Exception as exc:
        reason = str(exc)
        stop_step = TraceStep(
            node='stop',
            title='本轮停止',
            detail={'reason': reason, 'steps': steps},
        )
        trace.append(stop_step)
        yield stop_step
        return TurnResult(
            status='stopped',
            answer=f'本轮未能生成可发布的回答（{reason}），可展开右侧执行记录查看详情。',
            steps=steps,
            trace=trace,
            memory=memory.read(user_id),
            cited_articles=[],
        )


def run_turn(
    model: Any,
    memory: BlogMemory,
    user_id: int,
    question: str,
    history: list[dict[str, Any]] | None = None,
    use_blog_context: bool = True,
    on_trace: Callable[[TraceStep], None] | None = None,
) -> TurnResult:
    """同步执行一轮完整 Agent 对话（供单元测试或非流式调用）"""
    gen = iter_turn(
        model=model,
        memory=memory,
        user_id=user_id,
        question=question,
        history=history,
        use_blog_context=use_blog_context,
    )
    try:
        while True:
            step = next(gen)
            if on_trace:
                on_trace(step)
    except StopIteration as done:
        return done.value
