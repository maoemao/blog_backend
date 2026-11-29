import os
from datetime import timedelta

class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY', 'dev-secret-key-change-in-production')
    SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL', 'sqlite:///blog.db')
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    JWT_SECRET_KEY = os.environ.get('JWT_SECRET_KEY', 'jwt-secret-key-change-in-production')
    JWT_ACCESS_TOKEN_EXPIRES = timedelta(hours=24)
    ALLOW_REGISTER = os.environ.get('ALLOW_REGISTER', 'false').lower() == 'true'
    UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads'))
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024  # 限制单张图片最大 5MB

    # Gemini API & AI Chat 配置
    GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '')
    GEMINI_MODEL = os.environ.get('GEMINI_MODEL', 'gemini-3.8-flash')
    CHAT_DAILY_LIMIT = int(os.environ.get('CHAT_DAILY_LIMIT', '50'))
    LOG_FILE = os.environ.get('LOG_FILE', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs', 'app.jsonl'))

    # GitHub Markdown 文章同步配置（默认同步本仓库 docs/blog，私有仓库可配 GITHUB_TOKEN 或自动回退本地目录）
    GITHUB_SYNC_REPO = os.environ.get('GITHUB_SYNC_REPO', 'maoemao/blog_backend')
    GITHUB_SYNC_BRANCH = os.environ.get('GITHUB_SYNC_BRANCH', 'main')
    GITHUB_SYNC_PATH = os.environ.get('GITHUB_SYNC_PATH', 'docs/blog')
    GITHUB_TOKEN = os.environ.get('GITHUB_TOKEN', '')
    LOCAL_DOCS_DIR = os.environ.get(
        'LOCAL_DOCS_DIR',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'docs', 'blog'),
    )

class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    JWT_SECRET_KEY = 'test-jwt-secret'
    CHAT_DAILY_LIMIT = 50
