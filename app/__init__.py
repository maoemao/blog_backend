from flask import Flask
from flask_sqlalchemy import SQLAlchemy
from flask_cors import CORS
from flasgger import Swagger
from config import Config

db = SQLAlchemy()

swagger_config = {
    "headers": [],
    "specs": [
        {
            "endpoint": "apispec",
            "route": "/apispec.json",
            "rule_filter": lambda rule: True,
            "model_filter": lambda tag: True,
        }
    ],
    "static_url_path": "/flasgger_static",
    "swagger_ui": True,
    "specs_route": "/api-docs/",
    "SWAGGER_UI_DISABLE_CACHING": True,
}

swagger_template = {
    "swagger": "2.0",
    "info": {
        "title": "个人博客 API",
        "description": "基于 RESTful 规范的个人博客后端 API，支持用户认证、文章管理、分类标签和评论功能",
        "version": "1.0.0"
    },
    "basePath": "/",
    "securityDefinitions": {
        "Bearer": {
            "type": "apiKey",
            "name": "Authorization",
            "in": "header",
            "description": "JWT 认证令牌，格式: Bearer <token>"
        }
    }
}

def create_app(config_class=Config):
    app = Flask(__name__)
    app.config.from_object(config_class)

    CORS(app, resources={r"/api/*": {"origins": "*"}})

    db.init_app(app)
    Swagger(app, config=swagger_config, template=swagger_template)

    from app.utils.logger import init_structured_logger
    init_structured_logger(app.config['LOG_FILE'])

    from app.utils.middleware import RequestMiddleware
    RequestMiddleware(app)

    from app.routes.auth import auth_bp
    from app.routes.articles import articles_bp
    from app.routes.categories import categories_bp
    from app.routes.tags import tags_bp
    from app.routes.comments import comments_bp
    from app.routes.upload import upload_bp
    from app.routes.chat import chat_bp
    from app.routes.logs import logs_bp
    from app.routes.sync import sync_bp

    app.register_blueprint(auth_bp, url_prefix='/api/auth')
    app.register_blueprint(articles_bp, url_prefix='/api')
    app.register_blueprint(categories_bp, url_prefix='/api')
    app.register_blueprint(tags_bp, url_prefix='/api')
    app.register_blueprint(comments_bp, url_prefix='/api')
    app.register_blueprint(upload_bp)
    app.register_blueprint(chat_bp, url_prefix='/api')
    app.register_blueprint(logs_bp, url_prefix='/api')
    app.register_blueprint(sync_bp, url_prefix='/api')

    from app import models  # noqa: F401
    with app.app_context():
        db.create_all()
        # 兼容已有线上 SQLite 数据库：幂等检查并补齐 chat_turns.feedback 列
        try:
            from sqlalchemy import text
            cols = [row[1] for row in db.session.execute(text('PRAGMA table_info(chat_turns)')).fetchall()]
            if cols and 'feedback' not in cols:
                db.session.execute(text('ALTER TABLE chat_turns ADD COLUMN feedback VARCHAR(10)'))
                db.session.commit()
        except Exception:
            db.session.rollback()

    return app
