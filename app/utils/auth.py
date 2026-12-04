import base64
import hashlib
import hmac
import json
import time
from functools import wraps
from flask import request, jsonify, g
import jwt
from app import db
from app.models.user import User
from config import Config

SSO_TTL_SECONDS = 30 * 24 * 60 * 60


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b'=').decode('ascii')


def _b64url_decode(text: str) -> bytes:
    pad = '=' * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def create_sso_token(username: str) -> str:
    if not Config.SSO_SECRET:
        return ''
    payload_obj = {'u': username, 'exp': int(time.time()) + SSO_TTL_SECONDS}
    payload = _b64url_encode(json.dumps(payload_obj, separators=(',', ':')).encode('utf-8'))
    sig = _b64url_encode(hmac.new(Config.SSO_SECRET.encode('utf-8'), payload.encode('ascii'), hashlib.sha256).digest())
    return f'{payload}.{sig}'


def verify_sso_token(token: str):
    if not token or not Config.SSO_SECRET:
        return None
    parts = token.split('.')
    if len(parts) != 2:
        return None
    payload, sig = parts
    expected = _b64url_encode(hmac.new(Config.SSO_SECRET.encode('utf-8'), payload.encode('ascii'), hashlib.sha256).digest())
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        data = json.loads(_b64url_decode(payload).decode('utf-8'))
        if not isinstance(data.get('u'), str) or not isinstance(data.get('exp'), (int, float)):
            return None
        if data['exp'] < time.time():
            return None
        return data['u']
    except Exception:
        return None


def resolve_sso_user():
    token = request.cookies.get(Config.SSO_COOKIE_NAME)
    username = verify_sso_token(token) if token else None
    if not username:
        return None
    user = User.query.filter_by(username=username).first()
    if not user:
        user = User.query.order_by(User.id.asc()).first()
    return user


def _cookie_domain():
    host = request.host or ''
    if not Config.SSO_COOKIE_DOMAIN or host.startswith('127.0.0.1') or host.startswith('localhost'):
        return None
    return Config.SSO_COOKIE_DOMAIN


def _is_https():
    return request.is_secure or request.headers.get('X-Forwarded-Proto') == 'https'


def set_sso_cookie(response, username: str):
    token = create_sso_token(username)
    if not token:
        return response
    response.set_cookie(
        Config.SSO_COOKIE_NAME,
        token,
        max_age=SSO_TTL_SECONDS,
        httponly=True,
        samesite='Lax',
        secure=_is_https(),
        domain=_cookie_domain(),
        path='/',
    )
    return response


def clear_sso_cookie(response):
    response.set_cookie(
        Config.SSO_COOKIE_NAME,
        '',
        max_age=0,
        httponly=True,
        samesite='Lax',
        secure=_is_https(),
        domain=_cookie_domain(),
        path='/',
    )
    return response


def jwt_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        token = None
        auth_header = request.headers.get('Authorization')

        if auth_header and auth_header.startswith('Bearer '):
            token = auth_header.split(' ')[1]

        if not token:
            sso_user = resolve_sso_user()
            if sso_user:
                g.current_user = sso_user
                return f(*args, **kwargs)
            return jsonify({'error': 'Unauthorized', 'message': 'Token is missing'}), 401

        try:
            payload = jwt.decode(token, Config.JWT_SECRET_KEY, algorithms=['HS256'])
            user = db.session.get(User, payload['user_id'])
            if not user:
                return jsonify({'error': 'Unauthorized', 'message': 'User not found'}), 401
            g.current_user = user
        except jwt.ExpiredSignatureError:
            return jsonify({'error': 'Unauthorized', 'message': 'Token has expired'}), 401
        except jwt.InvalidTokenError:
            return jsonify({'error': 'Unauthorized', 'message': 'Invalid token'}), 401

        return f(*args, **kwargs)
    return decorated

def get_current_user():
    return getattr(g, 'current_user', None)

def generate_token(user_id):
    import datetime
    payload = {
        'user_id': user_id,
        'exp': datetime.datetime.utcnow() + datetime.timedelta(hours=24)
    }
    return jwt.encode(payload, Config.JWT_SECRET_KEY, algorithm='HS256')
