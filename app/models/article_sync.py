from datetime import datetime
from app import db


class ArticleSyncRecord(db.Model):
    """记录 GitHub/本地 Markdown 文件与站内文章的映射关系，保证重复同步时幂等更新而非重复创建"""
    __tablename__ = 'article_sync_records'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    source_path = db.Column(db.String(255), unique=True, nullable=False, index=True)
    article_id = db.Column(db.Integer, db.ForeignKey('articles.id', ondelete='CASCADE'), nullable=False, index=True)
    content_hash = db.Column(db.String(64), nullable=False)
    synced_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
