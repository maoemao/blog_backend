import json
import time
import uuid
import logging
from flask import request, g

from app.utils.logger import get_client_ip, log_event

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('blog_api')

SENSITIVE_KEYS = {'access_token', 'refresh_token', 'token', 'password', 'api_key', 'secret', 'email'}
MAX_RESPONSE_LOG_CHARS = 2000


def _should_skip_path(path: str) -> bool:
    return (
        path.startswith('/swagger')
        or path.startswith('/api-docs')
        or path.startswith('/flasgger_static')
        or path == '/apispec.json'
    )


def _redact_sensitive(obj):
    if isinstance(obj, dict):
        return {
            k: ('***' if str(k).lower() in SENSITIVE_KEYS else _redact_sensitive(v))
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [_redact_sensitive(item) for item in obj]
    return obj


def _extract_response_preview(response):
    """安全提取返回给前端的响应体（跳过 SSE 流与二进制，自动脱敏并截断过长内容）"""
    if response.direct_passthrough or response.is_streamed:
        return None
    mimetype = (response.mimetype or '').lower()
    if mimetype == 'text/event-stream':
        return '[SSE stream - 详见 SSE_END 日志的 response 字段]'
    if not (mimetype.startswith('application/json') or mimetype.startswith('text/')):
        return f'[{mimetype or "binary"} response]'

    try:
        raw_text = response.get_data(as_text=True)
    except Exception:
        return None

    if not raw_text:
        return ''

    if mimetype.startswith('application/json'):
        try:
            parsed = json.loads(raw_text)
            redacted = _redact_sensitive(parsed)
            serialized = json.dumps(redacted, ensure_ascii=False)
            if len(serialized) <= MAX_RESPONSE_LOG_CHARS:
                return redacted
            return serialized[:MAX_RESPONSE_LOG_CHARS] + f'...(truncated, total {len(serialized)} chars)'
        except json.JSONDecodeError:
            pass

    if len(raw_text) > MAX_RESPONSE_LOG_CHARS:
        return raw_text[:MAX_RESPONSE_LOG_CHARS] + f'...(truncated, total {len(raw_text)} chars)'
    return raw_text


class RequestMiddleware:
    def __init__(self, app=None):
        self.app = app
        if app is not None:
            self.init_app(app)

    def init_app(self, app):
        app.before_request(self.before_request)
        app.after_request(self.after_request)

    def before_request(self):
        if _should_skip_path(request.path):
            return

        g.request_id = str(uuid.uuid4())[:8]
        g.start_time = time.time()

    def after_request(self, response):
        if _should_skip_path(request.path):
            return response

        if hasattr(g, 'request_id') and hasattr(g, 'start_time'):
            elapsed = round((time.time() - g.start_time) * 1000, 2)
            response.headers['X-Request-ID'] = g.request_id
            response.headers['X-Response-Time'] = f'{elapsed:.2f}ms'

            # 查询日志面板本身不重复刷屏写入 api 日志
            if request.path != '/api/logs':
                ip = get_client_ip(request)
                status = response.status_code
                level = 'ERROR' if status >= 500 else ('WARNING' if status >= 400 else 'INFO')
                resp_preview = _extract_response_preview(response)
                meta = {
                    'method': request.method,
                    'path': request.path,
                    'status': status,
                    'duration_ms': elapsed,
                    'ip': ip,
                    'user_agent': (request.user_agent.string or '')[:80],
                }
                if resp_preview is not None:
                    meta['response'] = resp_preview

                log_event(
                    category='api',
                    event='HTTP_REQUEST',
                    level=level,
                    request_id=g.request_id,
                    message=f'{request.method} {request.path} -> {status} ({elapsed:.1f}ms)',
                    meta=meta,
                )

        return response


def get_request_id():
    return getattr(g, 'request_id', None)


def get_request_duration():
    if hasattr(g, 'start_time'):
        return (time.time() - g.start_time) * 1000
    return None


request_middleware = RequestMiddleware()
