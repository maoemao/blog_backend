import json
import logging
import os
from datetime import datetime, timedelta, timezone
from logging.handlers import RotatingFileHandler
from threading import Lock

CN_TZ = timezone(timedelta(hours=8))

_logger_lock = Lock()
_file_handler = None
_log_file_path = None


def _now_cn_str():
    return datetime.now(CN_TZ).strftime('%Y-%m-%d %H:%M:%S')


def get_client_ip(req) -> str:
    """优先提取 Cloudflare / Nginx 透传的真实客户端 IP"""
    if req is None:
        return '-'
    for header in ('CF-Connecting-IP', 'X-Real-IP', 'X-Forwarded-For'):
        val = req.headers.get(header)
        if val:
            return val.split(',')[0].strip()
    return req.remote_addr or '-'


def init_structured_logger(log_file: str):
    """初始化带自动轮转（5MB x 3）的 JSONL 结构化日志文件"""
    global _file_handler, _log_file_path
    with _logger_lock:
        if _log_file_path == log_file and _file_handler is not None:
            return
        log_dir = os.path.dirname(os.path.abspath(log_file))
        os.makedirs(log_dir, exist_ok=True)
        if _file_handler is not None:
            try:
                _file_handler.close()
            except Exception:
                pass
        _file_handler = RotatingFileHandler(
            log_file,
            maxBytes=5 * 1024 * 1024,
            backupCount=3,
            encoding='utf-8',
        )
        _file_handler.setFormatter(logging.Formatter('%(message)s'))
        _log_file_path = log_file


def get_log_file_path() -> str:
    return _log_file_path or os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        'logs',
        'app.jsonl',
    )


def log_event(
    category: str,
    event: str,
    message: str,
    level: str = 'INFO',
    request_id: str = '-',
    meta: dict | None = None,
):
    """同时写入 JSONL 结构化日志（供后台面板查询）和标准日志（供 journalctl 查看）"""
    record = {
        'ts': _now_cn_str(),
        'level': level.upper(),
        'category': category,
        'event': event,
        'request_id': request_id or '-',
        'message': message,
        'meta': meta or {},
    }

    line = json.dumps(record, ensure_ascii=False)

    # 1) 写入轮转 JSONL 文件
    with _logger_lock:
        if _file_handler is not None:
            try:
                log_rec = logging.LogRecord(
                    name='blog_structured',
                    level=getattr(logging, record['level'], logging.INFO),
                    pathname='',
                    lineno=0,
                    msg=line,
                    args=(),
                    exc_info=None,
                )
                _file_handler.emit(log_rec)
            except Exception:
                pass

    # 2) 同步输出到标准 logger，兼容 journalctl -u blog-backend
    std_logger = logging.getLogger('blog_api')
    log_fn = getattr(std_logger, record['level'].lower(), std_logger.info)
    log_fn(f"[{record['request_id']}] [{category.upper()}:{event}] {message}")


def read_recent_logs(
    category: str = 'all',
    level: str = 'all',
    query: str = '',
    limit: int = 100,
):
    """倒序读取最近的 JSONL 日志记录（最新在前），支持按类型/级别/关键词过滤"""
    path = get_log_file_path()
    if not os.path.exists(path):
        return []

    limit = max(1, min(int(limit or 100), 300))
    cat_filter = (category or 'all').lower()
    lvl_filter = (level or 'all').upper()
    q = (query or '').strip().lower()

    try:
        with open(path, 'r', encoding='utf-8', errors='replace') as f:
            lines = f.readlines()
    except OSError:
        return []

    results = []
    for raw in reversed(lines):
        raw = raw.strip()
        if not raw:
            continue
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue

        if cat_filter != 'all' and item.get('category') != cat_filter:
            continue
        if lvl_filter != 'ALL' and item.get('level') != lvl_filter:
            continue
        if q:
            haystack = json.dumps(item, ensure_ascii=False).lower()
            if q not in haystack:
                continue

        results.append(item)
        if len(results) >= limit:
            break

    return results
