from flask import Blueprint, jsonify, request

from app.utils.auth import jwt_required
from app.utils.logger import read_recent_logs

logs_bp = Blueprint('logs', __name__)


@logs_bp.route('/logs', methods=['GET'])
@jwt_required
def list_logs():
    """
    分页查询后台 API 与 SSE 结构化日志（需 JWT 鉴权，默认每页 20 条）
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
      - name: page
        in: query
        type: integer
        default: 1
        description: 页码
      - name: per_page
        in: query
        type: integer
        default: 20
        description: 每页条数（默认 20，最大 100）
    responses:
      200:
        description: 返回分页后的日志列表（最新在前）
      401:
        description: 未登录或 Token 无效
    """
    category = request.args.get('category', 'all')
    level = request.args.get('level', 'all')
    query = request.args.get('q', '')
    try:
        page = int(request.args.get('page', 1))
    except (TypeError, ValueError):
        page = 1
    try:
        per_page = int(request.args.get('per_page', request.args.get('limit', 20)))
    except (TypeError, ValueError):
        per_page = 20

    result = read_recent_logs(
        category=category,
        level=level,
        query=query,
        page=page,
        per_page=per_page,
    )
    return jsonify(result), 200
