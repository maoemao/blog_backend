import hmac
from flask import Blueprint, request, jsonify, make_response
from app import db
from app.models.user import User
from app.utils.auth import generate_token, resolve_sso_user, set_sso_cookie, clear_sso_cookie
from config import Config

auth_bp = Blueprint('auth', __name__)

@auth_bp.route('/register', methods=['POST'])
def register():
    """
    用户注册
    ---
    tags:
      - 认证
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          required:
            - username
            - email
            - password
          properties:
            username:
              type: string
              description: 用户名
            email:
              type: string
              format: email
              description: 邮箱
            password:
              type: string
              format: password
              description: 密码
    responses:
      201:
        description: 注册成功
        schema:
          type: object
          properties:
            message:
              type: string
            user:
              type: object
              properties:
                id:
                  type: integer
                username:
                  type: string
                email:
                  type: string
      400:
        description: 请求参数错误
      403:
        description: 已关闭公开注册
      409:
        description: 用户名或邮箱已存在
    """
    if not Config.ALLOW_REGISTER:
        return jsonify({'error': 'Forbidden', 'message': 'Registration is disabled'}), 403

    data = request.get_json()

    if not data:
        return jsonify({'error': 'Bad Request', 'message': 'No data provided'}), 400

    username = data.get('username')
    email = data.get('email')
    password = data.get('password')

    if not username or not email or not password:
        return jsonify({'error': 'Bad Request', 'message': 'Username, email and password are required'}), 400

    if User.query.filter_by(username=username).first():
        return jsonify({'error': 'Conflict', 'message': 'Username already exists'}), 409

    if User.query.filter_by(email=email).first():
        return jsonify({'error': 'Conflict', 'message': 'Email already exists'}), 409

    user = User(username=username, email=email)
    user.set_password(password)

    db.session.add(user)
    db.session.commit()

    return jsonify({
        'message': 'User registered successfully',
        'user': user.to_dict()
    }), 201

@auth_bp.route('/login', methods=['POST'])
def login():
    """
    用户登录
    ---
    tags:
      - 认证
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          required:
            - email
            - password
          properties:
            email:
              type: string
              format: email
              description: 邮箱
            password:
              type: string
              format: password
              description: 密码
    responses:
      200:
        description: 登录成功
        schema:
          type: object
          properties:
            access_token:
              type: string
              description: JWT 令牌
            user:
              type: object
              properties:
                id:
                  type: integer
                username:
                  type: string
                email:
                  type: string
      400:
        description: 请求参数错误
      401:
        description: 无效的凭据
    """
    data = request.get_json()

    if not data:
        return jsonify({'error': 'Bad Request', 'message': 'No data provided'}), 400

    account = (data.get('email') or data.get('username') or '').strip()
    password = data.get('password') or ''

    if not account or not password:
        return jsonify({'error': 'Bad Request', 'message': 'Username/email and password are required'}), 400

    user = None
    # 优先支持全站共享 SSO 账号密码直接登录
    if Config.SSO_PASS and hmac.compare_digest(account, Config.SSO_USER) and hmac.compare_digest(password, Config.SSO_PASS):
        user = User.query.filter_by(username=account).first() or User.query.order_by(User.id.asc()).first()
    else:
        candidate = User.query.filter((User.email == account) | (User.username == account)).first()
        if candidate and candidate.check_password(password):
            user = candidate

    if not user:
        return jsonify({'error': 'Unauthorized', 'message': 'Invalid credentials'}), 401

    token = generate_token(user.id)

    resp = make_response(jsonify({
        'access_token': token,
        'user': user.to_dict()
    }), 200)
    return set_sso_cookie(resp, user.username)


@auth_bp.route('/sso-session', methods=['GET'])
def sso_session():
    user = resolve_sso_user()
    if not user:
        return jsonify({'authenticated': False}), 200
    return jsonify({
        'authenticated': True,
        'access_token': generate_token(user.id),
        'user': user.to_dict()
    }), 200


@auth_bp.route('/logout', methods=['POST'])
def logout():
    resp = make_response(jsonify({'ok': True}), 200)
    return clear_sso_cookie(resp)
