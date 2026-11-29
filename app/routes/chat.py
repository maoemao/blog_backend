import http.client
import json
import os
import re
import socket
import ssl
import time
import uuid
from datetime import datetime, timedelta, timezone

from flask import Blueprint, Response, current_app, jsonify, request, stream_with_context
from sqlalchemy import or_

from app import db
from app.models.article import Article
from app.models.chat_usage import ChatUsage
from app.utils.auth import get_current_user, jwt_required
from app.utils.logger import get_client_ip, log_event
from app.utils.middleware import get_request_id

chat_bp = Blueprint('chat', __name__)

CN_TZ = timezone(timedelta(hours=8))
GEMINI_API_HOST = 'generativelanguage.googleapis.com'


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """强制使用 IPv4 连接 Google API，避免部分 VPS 上 IPv6 路由不通导致 60 秒卡死超时"""

    def connect(self):
        last_err = None
        for res in socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM):
            af, socktype, proto, _, sa = res
            sock = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(self.timeout)
                sock.connect(sa)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError as err:
                last_err = err
                if sock is not None:
                    sock.close()
        if last_err is not None:
            raise last_err
        raise OSError(f'无法解析 {self.host} 的 IPv4 地址')


def _today_str():
    """按东八区（UTC+8）计算当日日期，便于本地自然日重置额度"""
    return datetime.now(CN_TZ).strftime('%Y-%m-%d')


def _get_daily_limit():
    return int(current_app.config.get('CHAT_DAILY_LIMIT', 50))


def _get_gemini_api_key():
    return (current_app.config.get('GEMINI_API_KEY') or os.environ.get('GEMINI_API_KEY') or '').strip()


def _get_gemini_model():
    return (current_app.config.get('GEMINI_MODEL') or os.environ.get('GEMINI_MODEL') or 'gemini-3.8-flash').strip()


def _sse_event(payload: dict) -> str:
    """将 AG-UI 事件对象编码为标准 SSE 帧"""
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


def _search_blog_articles(query_text: str, limit: int = 3):
    """从 SQLite 博客文章表中按关键词检索相关笔记，作为轻量化 RAG 上下文"""
    tokens = [t for t in re.findall(r'[\u4e00-\u9fff]{2,}|[A-Za-z0-9_+#.-]{2,}', query_text or '') if len(t) <= 32]
    tokens = list(dict.fromkeys(tokens))[:5]

    articles = []
    if tokens:
        conditions = []
        for tok in tokens:
            like = f'%{tok}%'
            conditions.append(Article.title.ilike(like))
            conditions.append(Article.content.ilike(like))
        articles = (
            Article.query.filter(or_(*conditions))
            .order_by(Article.updated_at.desc())
            .limit(limit)
            .all()
        )

    matched_by_keyword = bool(articles)
    if not articles:
        # 没命中具体关键词时，附带最近 2 篇文章标题供助手了解博客主题
        articles = Article.query.order_by(Article.updated_at.desc()).limit(2).all()

    results = []
    for art in articles:
        snippet = (art.content or '').strip()
        if len(snippet) > 600:
            snippet = snippet[:600] + '...'
        results.append({
            'id': art.id,
            'title': art.title,
            'category': art.category.name if art.category else None,
            'snippet': snippet,
            'matched_by_keyword': matched_by_keyword,
        })
    return results


def _build_gemini_payload(messages, blog_articles):
    """将对话历史与检索到的博客上下文整理为 Gemini REST API 请求体"""
    system_lines = [
        '你是 Tony 个人博客的专属 AI 助手，请使用清晰、简洁、实用的中文回答问题。',
        '如果下方提供了站内博客文章摘录且与问题相关，请优先结合文章内容作答并注明文章标题；如果不相关则直接正常回答。',
    ]
    if blog_articles:
        system_lines.append('\n--- 站内检索到的博客文章参考 ---')
        for idx, art in enumerate(blog_articles, 1):
            cat = f"（分类：{art['category']}）" if art.get('category') else ''
            system_lines.append(f"[{idx}] 《{art['title']}》{cat}\n{art['snippet']}")

    contents = []
    for item in messages[-12:]:  # 仅保留最近 12 轮，控制上下文开销
        role = item.get('role', 'user')
        text = (item.get('content') or '').strip()
        if not text:
            continue
        gemini_role = 'model' if role in ('assistant', 'model') else 'user'
        contents.append({
            'role': gemini_role,
            'parts': [{'text': text}],
        })

    return {
        'systemInstruction': {
            'parts': [{'text': '\n'.join(system_lines)}]
        },
        'contents': contents,
        'generationConfig': {
            'temperature': 0.7,
        },
    }


def stream_gemini_sse(api_key: str, model: str, payload: dict):
    """
    通过强制 IPv4 的标准库 HTTPSConnection 调用 Gemini 官方 REST SSE 接口（零额外依赖），
    逐块 yield 生成的文本增量 delta。
    """
    path = f'/v1beta/models/{model}:streamGenerateContent?alt=sse'
    body = json.dumps(payload, ensure_ascii=False).encode('utf-8')
    headers = {
        'Content-Type': 'application/json; charset=utf-8',
        'x-goog-api-key': api_key,
    }

    conn = _IPv4HTTPSConnection(
        GEMINI_API_HOST,
        443,
        timeout=45,
        context=ssl.create_default_context(),
    )
    try:
        conn.request('POST', path, body=body, headers=headers)
        resp = conn.getresponse()
        if resp.status != 200:
            detail = resp.read().decode('utf-8', errors='replace')[:300]
            if resp.status == 503:
                raise RuntimeError(f'Gemini 模型 ({model}) 当前高峰拥挤 (HTTP 503)，请稍后重试或更换模型：{detail}')
            raise RuntimeError(f'Gemini API 请求失败 (HTTP {resp.status}): {detail}')

        while True:
            raw_line = resp.readline()
            if not raw_line:
                break
            line = raw_line.decode('utf-8', errors='replace').strip()
            if not line.startswith('data:'):
                continue
            data_str = line[5:].strip()
            if not data_str or data_str == '[DONE]':
                continue
            try:
                chunk = json.loads(data_str)
            except json.JSONDecodeError:
                continue

            candidates = chunk.get('candidates') or []
            if not candidates:
                continue
            parts = (candidates[0].get('content') or {}).get('parts') or []
            for part in parts:
                if part.get('thought'):
                    continue
                text = part.get('text')
                if text:
                    yield text
    except OSError as e:
        raise RuntimeError(f'无法连接 Gemini API: {e}') from e
    finally:
        conn.close()


@chat_bp.route('/chat/quota', methods=['GET'])
@jwt_required
def get_chat_quota():
    """
    查询当前登录用户的今日 AI 对话剩余额度（需 JWT 鉴权）
    ---
    tags:
      - AI 助手
    security:
      - Bearer: []
    responses:
      200:
        description: 返回今日已用次数、上限与剩余次数
      401:
        description: 未登录或 Token 无效
    """
    user = get_current_user()
    limit = _get_daily_limit()
    today = _today_str()
    usage = ChatUsage.query.filter_by(user_id=user.id, usage_date=today).first()
    used = usage.count if usage else 0

    return jsonify({
        'date': today,
        'used': used,
        'limit': limit,
        'remaining': max(0, limit - used),
        'configured': bool(_get_gemini_api_key()),
        'model': _get_gemini_model(),
    }), 200


@chat_bp.route('/chat', methods=['POST'])
@jwt_required
def chat_stream():
    """
    基于 AG-UI 协议的 SSE 流式 AI 对话接口（需 JWT 鉴权 + 每日 50 次限额）
    ---
    tags:
      - AI 助手
    security:
      - Bearer: []
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          properties:
            threadId:
              type: string
              description: 会话 ID（可选）
            use_blog_context:
              type: boolean
              description: 是否结合本站博客文章检索作答（默认 true）
            messages:
              type: array
              items:
                type: object
                properties:
                  role:
                    type: string
                  content:
                    type: string
            message:
              type: string
              description: 单条消息简写（与 messages 二选一）
    responses:
      200:
        description: text/event-stream（AG-UI 协议 JSON 事件流）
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

    # 强制校验并扣减当日额度（持久化在 SQLite 中，重启服务也不会清零）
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
    model = _get_gemini_model()

    # 预先在请求上下文内查好博客文章，避免流式生成器中长期占用 DB 会话
    blog_articles = _search_blog_articles(latest_user_msg) if use_blog_context else []
    gemini_payload = _build_gemini_payload(messages, blog_articles)
    req_id = get_request_id() or '-'
    client_ip = get_client_ip(request)
    username = user.username
    matched_count = sum(1 for a in blog_articles if a.get('matched_by_keyword'))

    @stream_with_context
    def generate():
        stream_start = time.time()
        ttft_ms = None
        chunk_count = 0
        char_count = 0
        reply_chunks = []
        completed = False
        errored = False

        log_event(
            category='sse',
            event='SSE_START',
            request_id=req_id,
            message=f'用户 {username} 发起流式对话（模型: {model}，命中笔记: {matched_count} 篇）',
            meta={
                'user': username,
                'ip': client_ip,
                'model': model,
                'thread_id': thread_id,
                'run_id': run_id,
                'use_blog_context': use_blog_context,
                'matched_articles': matched_count,
                'query_preview': latest_user_msg[:80],
            },
        )

        try:
            # 1) AG-UI 生命周期开始 + 推送最新额度快照
            yield _sse_event({
                'type': 'RUN_STARTED',
                'threadId': thread_id,
                'runId': run_id,
            })
            yield _sse_event({
                'type': 'STATE_SNAPSHOT',
                'snapshot': {
                    'quota': quota_snapshot,
                    'model': model,
                },
            })

            # 2) 如果开启了站内博客检索，推送 AG-UI Step + Tool Call 事件，让前端可视化 Agent 检索过程
            if use_blog_context:
                tool_call_id = f'tc_{uuid.uuid4().hex[:10]}'
                yield _sse_event({
                    'type': 'STEP_STARTED',
                    'stepName': 'search_blog_articles',
                })
                yield _sse_event({
                    'type': 'TOOL_CALL_START',
                    'toolCallId': tool_call_id,
                    'toolCallName': 'search_blog_articles',
                    'parentMessageId': message_id,
                })
                yield _sse_event({
                    'type': 'TOOL_CALL_ARGS',
                    'toolCallId': tool_call_id,
                    'delta': json.dumps({'query': latest_user_msg}, ensure_ascii=False),
                })
                yield _sse_event({
                    'type': 'TOOL_CALL_END',
                    'toolCallId': tool_call_id,
                })
                yield _sse_event({
                    'type': 'TOOL_CALL_RESULT',
                    'toolCallId': tool_call_id,
                    'messageId': f'tool_msg_{uuid.uuid4().hex[:10]}',
                    'role': 'tool',
                    'content': json.dumps([
                        {
                            'id': a['id'],
                            'title': a['title'],
                            'category': a['category'],
                            'matched': a['matched_by_keyword'],
                        }
                        for a in blog_articles
                    ], ensure_ascii=False),
                })
                yield _sse_event({
                    'type': 'STEP_FINISHED',
                    'stepName': 'search_blog_articles',
                })

            # 3) 流式调用 Gemini API，并按 AG-UI TEXT_MESSAGE_* 规范逐块推送
            yield _sse_event({
                'type': 'TEXT_MESSAGE_START',
                'messageId': message_id,
                'role': 'assistant',
            })

            try:
                for delta in stream_gemini_sse(api_key, model, gemini_payload):
                    if ttft_ms is None:
                        ttft_ms = round((time.time() - stream_start) * 1000, 1)
                        log_event(
                            category='sse',
                            event='SSE_FIRST_TOKEN',
                            request_id=req_id,
                            message=f'首字返回 TTFT={ttft_ms}ms（模型: {model}）',
                            meta={
                                'model': model,
                                'thread_id': thread_id,
                                'run_id': run_id,
                                'ttft_ms': ttft_ms,
                            },
                        )
                    chunk_count += 1
                    char_count += len(delta)
                    if char_count <= 2500:
                        reply_chunks.append(delta)
                    yield _sse_event({
                        'type': 'TEXT_MESSAGE_CONTENT',
                        'messageId': message_id,
                        'delta': delta,
                    })
            except Exception as exc:
                errored = True
                total_ms = round((time.time() - stream_start) * 1000, 1)
                log_event(
                    category='sse',
                    event='SSE_ERROR',
                    level='ERROR',
                    request_id=req_id,
                    message=f'流式生成失败 ({total_ms}ms): {str(exc)[:160]}',
                    meta={
                        'model': model,
                        'thread_id': thread_id,
                        'run_id': run_id,
                        'total_ms': total_ms,
                        'error': str(exc)[:300],
                    },
                )
                yield _sse_event({
                    'type': 'TEXT_MESSAGE_END',
                    'messageId': message_id,
                })
                yield _sse_event({
                    'type': 'RUN_ERROR',
                    'message': str(exc),
                    'code': 'GEMINI_STREAM_ERROR',
                })
                return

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
            full_reply = ''.join(reply_chunks)
            if char_count > len(full_reply):
                full_reply += f'...(truncated, total {char_count} chars)'
            log_event(
                category='sse',
                event='SSE_END',
                request_id=req_id,
                message=f'流式对话完成：总耗时 {total_ms}ms，TTFT {ttft_ms or 0}ms，输出 {char_count} 字（{chunk_count} chunks）',
                meta={
                    'user': username,
                    'model': model,
                    'thread_id': thread_id,
                    'run_id': run_id,
                    'ttft_ms': ttft_ms,
                    'total_ms': total_ms,
                    'chunks': chunk_count,
                    'chars': char_count,
                    'quota_remaining': quota_snapshot['remaining'],
                    'response': full_reply,
                },
            )
        finally:
            if not completed and not errored:
                total_ms = round((time.time() - stream_start) * 1000, 1)
                partial_reply = ''.join(reply_chunks)
                log_event(
                    category='sse',
                    event='SSE_ABORTED',
                    level='WARNING',
                    request_id=req_id,
                    message=f'客户端中途断开或手动停止（已耗时 {total_ms}ms，已输出 {char_count} 字）',
                    meta={
                        'user': username,
                        'model': model,
                        'thread_id': thread_id,
                        'run_id': run_id,
                        'total_ms': total_ms,
                        'chunks': chunk_count,
                        'chars': char_count,
                        'response': partial_reply,
                    },
                )

    headers = {
        'Cache-Control': 'no-cache, no-transform',
        'X-Accel-Buffering': 'no',
    }
    return Response(generate(), mimetype='text/event-stream; charset=utf-8', headers=headers)
