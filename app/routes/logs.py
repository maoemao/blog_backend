from flask import Blueprint, jsonify, request

from app.utils.auth import jwt_required
from app.utils.logger import read_recent_logs

logs_bp = Blueprint('logs', __name__)


@logs_bp.route('/logs', methods=['GET'])
@jwt_required
def list_logs():
    """
    查询后台 API 与 SSE 结构化日志（需 JWT 鉴权）
    ---
    tags:
      - 系统日志
    security:
      - Bearer: []
    parameters:
      - name: category
        in: query
        type: string
        default: all
        description: 日志类型过滤（all / api / sse）
      - name: level
        in: query
        type: string
        default: all
        description: 级别过滤（all / INFO / WARNING / ERROR）
      - name: q
        in: query
        type: string
        description: 关键词搜索
      - name: limit
        in: query
        type: integer
        default: 100
        description: 返回条数（最大 300）
    responses:
      200:
        description: 返回最近的日志列表（最新在前）
      401:
        description: 未登录或 Token 无效
    """
    category = request.args.get('category', 'all')
    level = request.args.get('level', 'all')
    query = request.args.get('q', '')
    try:
        limit = int(request.args.get('limit', 100))
    except (TypeError, ValueError):
        limit = 100

    items = read_recent_logs(category=category, level=level, query=query, limit=limit)
    return jsonify({
        'total': len(items),
        'items': items,
    }), 200
