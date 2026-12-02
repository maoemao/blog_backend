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
from app.agent.rag import get_rag_stats, reindex_all_articles
from app.models.chat_turn import ChatTurn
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


def _get_gemini_fallback_models() -> list[str]:
    raw = (
        current_app.config.get('GEMINI_FALLBACK_MODELS')
        or os.environ.get('GEMINI_FALLBACK_MODELS')
        or 'gemini-3.8-flash,gemini-3.5-flash-lite'
    )
    return [m.strip() for m in str(raw).split(',') if m.strip()]


def _create_model(api_key: str, model_name: str):
    """模型工厂函数（便于单元测试通过 monkeypatch 注入假模型）"""
    return GeminiModel(
        api_key=api_key,
        model=model_name,
        fallback_models=_get_gemini_fallback_models(),
    )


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
        'rag': get_rag_stats(),
    }), 200


@chat_bp.route('/chat/rag/status', methods=['GET'])
@jwt_required
def get_chat_rag_status():
    """
    查询站内博客 RAG 向量索引覆盖率与切片统计
    ---
    tags:
      - AI 助手
    security:
      - Bearer: []
    responses:
      200:
        description: 返回已索引文章数、总文章数与切片总数
    """
    return jsonify(get_rag_stats()), 200


@chat_bp.route('/chat/rag/reindex', methods=['POST'])
@jwt_required
def trigger_chat_rag_reindex():
    """
    触发站内博客 RAG 向量索引构建（默认增量，传 force=true 可全量重建）
    ---
    tags:
      - AI 助手
    security:
      - Bearer: []
    responses:
      200:
        description: 返回本次建索引统计结果
      503:
        description: 尚未配置 GEMINI_API_KEY
    """
    user = get_current_user()
    api_key = _get_gemini_api_key()
    if not api_key:
        return jsonify({'error': 'Service Unavailable', 'message': '服务端尚未配置 GEMINI_API_KEY，无法构建向量索引'}), 503

    data = request.get_json(silent=True) or {}
    force = bool(data.get('force', False))
    batch_limit = max(0, min(50, int(data.get('batch_limit', 0) or 0)))
    throttle_sec = 0.0 if current_app.config.get('TESTING') else 0.35
    t0 = time.time()
    report = reindex_all_articles(
        api_key=api_key,
        force=force,
        batch_limit=batch_limit,
        throttle_sec=throttle_sec,
    )
    duration_ms = round((time.time() - t0) * 1000, 1)
    stats = get_rag_stats()

    log_event(
        category='api',
        event='RAG_REINDEX',
        request_id=get_request_id() or '-',
        message=f'RAG 向量索引完成（{duration_ms}ms）：新增/更新 {report["indexed"]} 篇，跳过 {report["skipped"]} 篇，失败 {report["failed"]} 篇，总切片 {stats["total_chunks"]}',
        meta={'user': user.username, 'force': force, 'duration_ms': duration_ms, **report},
    )
    return jsonify({**report, 'duration_ms': duration_ms, 'rag': stats}), 200


@chat_bp.route('/chat/history', methods=['GET'])
@jwt_required
def get_chat_history():
    """
    分页查询当前用户的 AI 助手历史对话记录（默认每页 5 条，按最新倒序）
    ---
    tags:
      - AI 助手
    security:
      - Bearer: []
    parameters:
      - name: page
        in: query
        type: integer
        default: 1
      - name: per_page
        in: query
        type: integer
        default: 5
    responses:
      200:
        description: 返回分页后的对话历史列表
      401:
        description: 未登录或 Token 无效
    """
    user = get_current_user()
    page = max(1, request.args.get('page', 1, type=int) or 1)
    per_page = request.args.get('per_page', 5, type=int) or 5
    per_page = max(1, min(50, per_page))

    query = ChatTurn.query.filter_by(user_id=user.id).order_by(ChatTurn.id.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)

    return jsonify({
        'items': [item.to_dict() for item in pagination.items],
        'total': pagination.total,
        'page': pagination.page,
        'per_page': pagination.per_page,
        'pages': pagination.pages,
        'has_more': pagination.has_next,
    }), 200


@chat_bp.route('/chat/history', methods=['DELETE'])
@jwt_required
def clear_chat_history():
    """
    清空当前用户的全部 AI 对话历史记录
    ---
    tags:
      - AI 助手
    security:
      - Bearer: []
    responses:
      200:
        description: 清空成功
    """
    user = get_current_user()
    deleted = ChatTurn.query.filter_by(user_id=user.id).delete()
    db.session.commit()
    return jsonify({'deleted': deleted}), 200


@chat_bp.route('/chat/history/<int:turn_id>', methods=['DELETE'])
@jwt_required
def delete_chat_history_item(turn_id):
    """
    删除当前用户的单条 AI 对话历史记录
    ---
    tags:
      - AI 助手
    security:
      - Bearer: []
    responses:
      200:
        description: 删除成功
      404:
        description: 记录不存在
    """
    user = get_current_user()
    turn = ChatTurn.query.filter_by(id=turn_id, user_id=user.id).first()
    if not turn:
        return jsonify({'error': 'Not Found', 'message': '对话记录不存在'}), 404
    db.session.delete(turn)
    db.session.commit()
    return jsonify({'deleted': 1, 'id': turn_id}), 200


@chat_bp.route('/chat/history/<int:turn_id>/feedback', methods=['POST'])
@jwt_required
def set_chat_history_feedback(turn_id):
    """
    为单条 AI 对话回复提交 👍 / 👎 反馈（用于沉淀 RAG 评测集）
    ---
    tags:
      - AI 助手
    security:
      - Bearer: []
    responses:
      200:
        description: 反馈已保存
      400:
        description: 参数非法
      404:
        description: 对话记录不存在
    """
    user = get_current_user()
    turn = ChatTurn.query.filter_by(id=turn_id, user_id=user.id).first()
    if not turn:
        return jsonify({'error': 'Not Found', 'message': '对话记录不存在'}), 404

    data = request.get_json(silent=True) or {}
    fb = data.get('feedback')
    if fb not in ('up', 'down', None, ''):
        return jsonify({'error': 'Bad Request', 'message': 'feedback 仅支持 up / down / null'}), 400

    turn.feedback = fb or None
    db.session.commit()
    return jsonify({'id': turn.id, 'feedback': turn.feedback}), 200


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
    include_history = data.get('include_history', True) is not False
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
                'include_history': include_history,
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
                history=messages if include_history else [],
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

            # 持久化保存本轮对话（含执行轨迹与引用文章）到 SQLite
            saved_turn_id = None
            saved_created_at = None
            try:
                turn_record = ChatTurn(
                    user_id=user_id,
                    thread_id=thread_id,
                    question=latest_user_msg,
                    answer=turn_result.answer or '',
                    status=turn_result.status or 'ok',
                    model=model_name,
                    steps=turn_result.steps or 0,
                    duration_ms=int((time.time() - stream_start) * 1000),
                    cited_articles_json=json.dumps(turn_result.cited_articles or [], ensure_ascii=False),
                    trace_json=json.dumps([t.to_dict() for t in (turn_result.trace or [])], ensure_ascii=False),
                )
                db.session.add(turn_record)
                db.session.commit()
                saved_turn_id = turn_record.id
                saved_created_at = turn_record.created_at.isoformat() + 'Z'
            except Exception:
                db.session.rollback()

            # 同步最新的 SQLite 记忆、模型调用步数与已保存的 turn_id 到前端
            yield _sse_event({
                'type': 'STATE_SNAPSHOT',
                'snapshot': {
                    'quota': quota_snapshot,
                    'model': model_name,
                    'steps': turn_result.steps,
                    'status': turn_result.status,
                    'memory': turn_result.memory.to_dict() if turn_result.memory else None,
                    'cited_articles': turn_result.cited_articles,
                    'turn_id': saved_turn_id,
                    'created_at': saved_created_at,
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
