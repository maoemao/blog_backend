from app.routes.auth import auth_bp
from app.routes.articles import articles_bp
from app.routes.categories import categories_bp
from app.routes.tags import tags_bp
from app.routes.comments import comments_bp
from app.routes.chat import chat_bp
from app.routes.logs import logs_bp
from app.routes.sync import sync_bp

__all__ = ['auth_bp', 'articles_bp', 'categories_bp', 'tags_bp', 'comments_bp', 'chat_bp', 'logs_bp', 'sync_bp']
