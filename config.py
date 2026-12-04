import os
from datetime import timedelta

class Config:
    SECRET_KEY = os.environ.get('SECRET_KEY', 'dev-secret-key-change-in-production')
    SQLALCHEMY_DATABASE_URI = os.environ.get('DATABASE_URL', 'sqlite:///blog.db')
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    JWT_SECRET_KEY = os.environ.get('JWT_SECRET_KEY', 'jwt-secret-key-change-in-production')
    JWT_ACCESS_TOKEN_EXPIRES = timedelta(hours=24)
    SSO_COOKIE_NAME = 'tony_sso'
    SSO_USER = os.environ.get('SSO_USER', 'tony')
    SSO_PASS = os.environ.get('SSO_PASS', '')
    SSO_SECRET = os.environ.get('SSO_SECRET', '')
    SSO_COOKIE_DOMAIN = os.environ.get('SSO_COOKIE_DOMAIN', '')
    ALLOW_REGISTER = os.environ.get('ALLOW_REGISTER', 'false').lower() == 'true'
    UPLOAD_FOLDER = os.environ.get('UPLOAD_FOLDER', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'uploads'))
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024  # 限制单张图片最大 5MB

    # Gemini API & AI Chat 配置
    GEMINI_API_KEY = os.environ.get('GEMINI_API_KEY', '')
    GEMINI_MODEL = os.environ.get('GEMINI_MODEL', 'gemini-3.8-flash')
    GEMINI_FALLBACK_MODELS = os.environ.get(
        'GEMINI_FALLBACK_MODELS',
        'gemini-3.8-flash,gemini-3.5-flash-lite,gemini-3.1-flash-lite',
    )
    CHAT_DAILY_LIMIT = int(os.environ.get('CHAT_DAILY_LIMIT', '50'))
    LOG_FILE = os.environ.get('LOG_FILE', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'logs', 'app.jsonl'))

    # GitHub Markdown 文章同步配置（支持多仓库/多目录，默认同步本仓库 docs/blog + my-ai-journey 两个专栏）
    GITHUB_SYNC_REPO = os.environ.get('GITHUB_SYNC_REPO', 'maoemao/blog_backend')
    GITHUB_SYNC_BRANCH = os.environ.get('GITHUB_SYNC_BRANCH', 'main')
    GITHUB_SYNC_PATH = os.environ.get('GITHUB_SYNC_PATH', 'docs/blog')
    GITHUB_TOKEN = os.environ.get('GITHUB_TOKEN', '')
    LOCAL_DOCS_DIR = os.environ.get(
        'LOCAL_DOCS_DIR',
        os.path.join(os.path.dirname(os.path.abspath(__file__)), 'docs', 'blog'),
    )
    GITHUB_SYNC_SOURCES = [
        {
            'repo': GITHUB_SYNC_REPO,
            'branch': GITHUB_SYNC_BRANCH,
            'path': GITHUB_SYNC_PATH,
            'module': None,  # 按子文件夹名自动映射模块（博客搭建 / AI聊天模块 / 日志系统）
            'use_repo_prefix': False,  # 兼容已有的 docs/blog/... 映射记录
            'local_dir': LOCAL_DOCS_DIR,
        },
        {
            'repo': 'maoemao/my-ai-journey',
            'branch': 'main',
            'path': 'agent_handbook',
            'module': 'Agent 学习手册',
            'use_repo_prefix': True,
            'local_dir': '',
        },
        {
            'repo': 'maoemao/my-ai-journey',
            'branch': 'main',
            'path': 'my_ai_knowledge_base',
            'module': 'AI 知识库',
            'use_repo_prefix': True,
            'local_dir': '',
        },
    ]

class TestConfig(Config):
    TESTING = True
    SQLALCHEMY_DATABASE_URI = 'sqlite:///:memory:'
    JWT_SECRET_KEY = 'test-jwt-secret'
    CHAT_DAILY_LIMIT = 50
