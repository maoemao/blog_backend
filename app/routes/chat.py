import json
import os
import time
import uuid
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, current_app, jsonify, request, stream_with_context

from app import db
from app.agent.graph import iter_turn
from app.agent.memory import BlogMemory
from app.agent.model import GeminiModel
from app.models.chat_usage import ChatUsage
from app.utils.auth import get_current_user, jwt_required
from app.utils.logger import get_client_ip, log_event
from app.utils.middleware import get_request_id

chat_bp = Blueprint('chat', __name__)

CN_TZ = timezone(timedelta(hours=8))


def _today_str():
    """按东八区（UTC+8）计算当日日期，便于本地自然日重置额度"""
    return datetime.now(CN_TZ).strftime('%Y-%m-%d')


def _get_daily_limit():
    return int(current_app.config.get('CHAT_DAILY_LIMIT', 50))


def _get_gemini_api_key():
    return (current_app.config.get('GEMINI_API_KEY') or os.environ.get('GEMINI_API_KEY') or '').strip()


def _get_gemini_model():
    return (current_app.config.get('GEMINI_MODEL') or os.environ.get('GEMINI_MODEL') or 'gemini-3.1-flash-lite').strip()


def _create_model(api_key: str, model_name: str):
    """模型工厂函数（便于单元测试通过 monkeypatch 注入假模型）"""
    return GeminiModel(api_key=api_key, model=model_name)


def _sse_event(payload: dict) -> str:
    """将 AG-UI / TRACE_STEP 事件对象编码为标准 SSE 帧"""
    if 'timestamp' not in payload:
        payload['timestamp'] = int(time.time() * 1000)
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


def _get_or_create_usage(user_id: int, usage_date: str) -> ChatUsage:
    usage = ChatUsage.query.filter_by(user_id=user_id, usage_date=usage_date).first()
    if not usage:
        usage = ChatUsage(user_id=user_id, usage_date=usage_date, count=0)
        db.session.add(usage)
        db.session.flush()
    return usage


@chat_bp.route('/chat/quota', methods=['GET'])
@jwt_required
def get_chat_quota():
    """
    查询当前登录用户的今日 AI 对话剩余额度与 SQLite 持久化记忆（需 JWT 鉴权）
    ---
    tags:
      - AI 助手
    security:
      - Bearer: []
    responses:
      200:
        description: 返回今日已用次数、上限、剩余次数与已保存偏好
      401:
        description: 未登录或 Token 无效
    """
    user = get_current_user()
    limit = _get_daily_limit()
    today = _today_str()
    usage = ChatUsage.query.filter_by(user_id=user.id, usage_date=today).first()
    used = usage.count if usage else 0
    pref = BlogMemory().read(user.id)

    return jsonify({
        'date': today,
        'used': used,
        'limit': limit,
        'remaining': max(0, limit - used),
        'configured': bool(_get_gemini_api_key()),
        'model': _get_gemini_model(),
        'memory': pref.to_dict() if pref else None,
    }), 200


@chat_bp.route('/chat', methods=['POST'])
@jwt_required
def chat_stream():
    """
    基于 chat_agent_learning 架构（Memory + Graph + Tools + Harness）的 AG-UI SSE 流式对话接口
    ---
    tags:
      - AI 助手
    security:
      - Bearer: []
    responses:
      200:
        description: text/event-stream（AG-UI + TRACE_STEP 事件流）
      400:
        description: 请求参数缺失
      401:
        description: 未登录或 Token 无效
      429:
        description: 已达今日 50 次对话上限
      503:
        description: 服务端尚未配置 GEMINI_API_KEY
    """
    user = get_current_user()
    data = request.get_json(silent=True) or {}

    messages = data.get('messages')
    if not messages and data.get('message'):
        messages = [{'role': 'user', 'content': str(data.get('message'))}]

    if not isinstance(messages, list) or not messages:
        return jsonify({'error': 'Bad Request', 'message': '请提供有效的 messages 或 message'}), 400

    latest_user_msg = ''
    for item in reversed(messages):
        if item.get('role', 'user') == 'user' and (item.get('content') or '').strip():
            latest_user_msg = item['content'].strip()
            break

    if not latest_user_msg:
        return jsonify({'error': 'Bad Request', 'message': '消息内容不能为空'}), 400

    api_key = _get_gemini_api_key()
    if not api_key:
        return jsonify({
            'error': 'Service Unavailable',
            'message': '服务端尚未配置 GEMINI_API_KEY，请在 .env 中配置后重启服务',
        }), 503

    limit = _get_daily_limit()
    today = _today_str()
    usage = _get_or_create_usage(user.id, today)
    if usage.count >= limit:
        return jsonify({
            'error': 'Too Many Requests',
            'message': f'今日对话次数已达上限（{limit}/{limit}），明天 00:00 自动重置',
            'quota': usage.to_dict(limit),
        }), 429

    usage.count += 1
    db.session.commit()
    quota_snapshot = usage.to_dict(limit)

    thread_id = str(data.get('threadId') or f'thread_{uuid.uuid4().hex[:12]}')
    run_id = f'run_{uuid.uuid4().hex[:12]}'
    message_id = f'msg_{uuid.uuid4().hex[:12]}'
    use_blog_context = data.get('use_blog_context', True) is not False
    model_name = _get_gemini_model()

    req_id = get_request_id() or '-'
    client_ip = get_client_ip(request)
    username = user.username
    user_id = user.id

    @stream_with_context
    def generate():
        stream_start = time.time()
        ttft_ms = None
        chunk_count = 0
        char_count = 0
        completed = False
        errored = False
        final_answer = ''

        log_event(
            category='sse',
            event='SSE_START',
            request_id=req_id,
            message=f'用户 {username} 发起 Agent 对话（模型: {model_name}）',
            meta={
                'user': username,
                'ip': client_ip,
                'model': model_name,
                'thread_id': thread_id,
                'run_id': run_id,
                'use_blog_context': use_blog_context,
                'query_preview': latest_user_msg[:80],
            },
        )

        try:
            yield _sse_event({
                'type': 'RUN_STARTED',
                'threadId': thread_id,
                'runId': run_id,
            })
            yield _sse_event({
                'type': 'STATE_SNAPSHOT',
                'snapshot': {
                    'quota': quota_snapshot,
                    'model': model_name,
                },
            })

            memory = BlogMemory()
            model = _create_model(api_key, model_name)
            gen = iter_turn(
                model=model,
                memory=memory,
                user_id=user_id,
                question=latest_user_msg,
                history=messages,
                use_blog_context=use_blog_context,
            )

            turn_result = None
            try:
                while True:
                    step = next(gen)
                    # 实时推送与 chat_agent_learning 完全一致的 TraceStep（node / title / detail）
                    yield _sse_event({
                        'type': 'TRACE_STEP',
                        'step': step.to_dict(),
                    })
                    # 若为 tools 节点，额外推送标准 AG-UI TOOL_CALL_RESULT 便于前端展示引用胶囊
                    if step.node == 'tools' and isinstance(step.detail, dict):
                        req_tc = step.detail.get('request') or {}
                        yield _sse_event({
                            'type': 'TOOL_CALL_RESULT',
                            'toolCallId': req_tc.get('id', ''),
                            'toolCallName': step.title,
                            'content': json.dumps(step.detail.get('result') or {}, ensure_ascii=False),
                        })
            except StopIteration as stop:
                turn_result = stop.value

            if turn_result is None:
                raise RuntimeError('Agent 未返回结果')

            # 同步最新的 SQLite 记忆与模型调用步数到前端
            yield _sse_event({
                'type': 'STATE_SNAPSHOT',
                'snapshot': {
                    'quota': quota_snapshot,
                    'model': model_name,
                    'steps': turn_result.steps,
                    'status': turn_result.status,
                    'memory': turn_result.memory.to_dict() if turn_result.memory else None,
                    'cited_articles': turn_result.cited_articles,
                },
            })

            yield _sse_event({
                'type': 'TEXT_MESSAGE_START',
                'messageId': message_id,
                'role': 'assistant',
            })

            # 分块推送最终回复，保持前端打字机与首字日志体验
            final_answer = turn_result.answer or ''
            step_size = 24
            for i in range(0, len(final_answer), step_size):
                delta = final_answer[i:i + step_size]
                if ttft_ms is None:
                    ttft_ms = round((time.time() - stream_start) * 1000, 1)
                    log_event(
                        category='sse',
                        event='SSE_FIRST_TOKEN',
                        request_id=req_id,
                        message=f'首字返回 TTFT={ttft_ms}ms（模型: {model_name}，调用 {turn_result.steps} 次）',
                        meta={
                            'model': model_name,
                            'thread_id': thread_id,
                            'run_id': run_id,
                            'ttft_ms': ttft_ms,
                            'steps': turn_result.steps,
                        },
                    )
                chunk_count += 1
                char_count += len(delta)
                yield _sse_event({
                    'type': 'TEXT_MESSAGE_CONTENT',
                    'messageId': message_id,
                    'delta': delta,
                })

            yield _sse_event({
                'type': 'TEXT_MESSAGE_END',
                'messageId': message_id,
            })
            yield _sse_event({
                'type': 'RUN_FINISHED',
                'threadId': thread_id,
                'runId': run_id,
            })

            completed = True
            total_ms = round((time.time() - stream_start) * 1000, 1)
            reply_preview = final_answer if len(final_answer) <= 2500 else final_answer[:2500] + f'...(truncated, total {len(final_answer)} chars)'
            log_event(
                category='sse',
                event='SSE_END',
                request_id=req_id,
                message=f'Agent 对话完成：总耗时 {total_ms}ms，模型调用 {turn_result.steps} 次，输出 {char_count} 字',
                meta={
                    'user': username,
                    'model': model_name,
                    'thread_id': thread_id,
                    'run_id': run_id,
                    'steps': turn_result.steps,
                    'status': turn_result.status,
                    'ttft_ms': ttft_ms,
                    'total_ms': total_ms,
                    'chunks': chunk_count,
                    'chars': char_count,
                    'quota_remaining': quota_snapshot['remaining'],
                    'response': reply_preview,
                },
            )
        except Exception as exc:
            errored = True
            total_ms = round((time.time() - stream_start) * 1000, 1)
            log_event(
                category='sse',
                event='SSE_ERROR',
                level='ERROR',
                request_id=req_id,
                message=f'Agent 执行失败 ({total_ms}ms): {str(exc)[:160]}',
                meta={
                    'model': model_name,
                    'thread_id': thread_id,
                    'run_id': run_id,
                    'total_ms': total_ms,
                    'error': str(exc)[:300],
                },
            )
            yield _sse_event({
                'type': 'RUN_ERROR',
                'message': str(exc),
                'code': 'AGENT_RUN_ERROR',
            })
        finally:
            if not completed and not errored:
                total_ms = round((time.time() - stream_start) * 1000, 1)
                log_event(
                    category='sse',
                    event='SSE_ABORTED',
                    level='WARNING',
                    request_id=req_id,
                    message=f'客户端中途断开或手动停止（已耗时 {total_ms}ms，已输出 {char_count} 字）',
                    meta={
                        'user': username,
                        'model': model_name,
                        'thread_id': thread_id,
                        'run_id': run_id,
                        'total_ms': total_ms,
                        'chunks': chunk_count,
                        'chars': char_count,
                        'response': final_answer[:char_count],
                    },
                )

    headers = {
        'Cache-Control': 'no-cache, no-transform',
        'X-Accel-Buffering': 'no',
    }
    return Response(generate(), mimetype='text/event-stream; charset=utf-8', headers=headers)
