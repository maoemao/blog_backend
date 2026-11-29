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


def _should_skip_path(path: str) -> bool:
    return (
        path.startswith('/swagger')
        or path.startswith('/api-docs')
        or path.startswith('/flasgger_static')
        or path == '/apispec.json'
    )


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
                log_event(
                    category='api',
                    event='HTTP_REQUEST',
                    level=level,
                    request_id=g.request_id,
                    message=f'{request.method} {request.path} -> {status} ({elapsed:.1f}ms)',
                    meta={
                        'method': request.method,
                        'path': request.path,
                        'status': status,
                        'duration_ms': elapsed,
                        'ip': ip,
                        'user_agent': (request.user_agent.string or '')[:80],
                    },
                )

        return response


def get_request_id():
    return getattr(g, 'request_id', None)


def get_request_duration():
    if hasattr(g, 'start_time'):
        return (time.time() - g.start_time) * 1000
    return None


request_middleware = RequestMiddleware()
