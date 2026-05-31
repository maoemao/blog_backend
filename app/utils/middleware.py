import time
import uuid
import logging
from flask import request, g, jsonify

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(name)s - %(levelname)s - %(message)s'
)
logger = logging.getLogger('blog_api')

class RequestMiddleware:
    def __init__(self, app=None):
        self.app = app
        if app is not None:
            self.init_app(app)

    def init_app(self, app):
        app.before_request(self.before_request)
        app.after_request(self.after_request)

    def before_request(self):
        if request.path.startswith('/swagger'):
            return
        if request.path.startswith('/api-docs'):
            return
        if request.path.startswith('/flasgger_static'):
            return
        if request.path == '/apispec.json':
            return

        g.request_id = str(uuid.uuid4())[:8]
        g.start_time = time.time()

        logger.info(
            f"[{g.request_id}] {request.method} {request.path} - "
            f"IP: {request.remote_addr} - "
            f"User-Agent: {request.user_agent.string[:50]}"
        )

    def after_request(self, response):
        if request.path.startswith('/swagger'):
            return response
        if request.path.startswith('/api-docs'):
            return response
        if request.path.startswith('/flasgger_static'):
            return response
        if request.path == '/apispec.json':
            return response

        if hasattr(g, 'request_id') and hasattr(g, 'start_time'):
            elapsed = (time.time() - g.start_time) * 1000

            logger.info(
                f"[{g.request_id}] {request.method} {request.path} - "
                f"Status: {response.status_code} - "
                f"Duration: {elapsed:.2f}ms"
            )

            response.headers['X-Request-ID'] = g.request_id
            response.headers['X-Response-Time'] = f'{elapsed:.2f}ms'

        return response

def get_request_id():
    return getattr(g, 'request_id', None)

def get_request_duration():
    if hasattr(g, 'start_time'):
        return (time.time() - g.start_time) * 1000
    return None

request_middleware = RequestMiddleware()
