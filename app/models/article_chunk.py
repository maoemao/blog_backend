import json
from datetime import datetime
from app import db


class ArticleChunk(db.Model):
    """存储文章切块（Chunk）及其归一化后的 Gemini Embedding 向量，用于 SQLite 轻量级 Hybrid RAG"""
    __tablename__ = 'article_chunks'
    __table_args__ = (
        db.UniqueConstraint('article_id', 'chunk_index', name='uq_article_chunk_idx'),
    )

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    article_id = db.Column(db.Integer, db.ForeignKey('articles.id', ondelete='CASCADE'), nullable=False, index=True)
    chunk_index = db.Column(db.Integer, nullable=False)
    heading = db.Column(db.String(200), nullable=False, default='')
    content = db.Column(db.Text, nullable=False)
    content_hash = db.Column(db.String(64), nullable=False, index=True)
    embedding_model = db.Column(db.String(64), nullable=False, default='gemini-embedding-001')
    embedding_json = db.Column(db.Text, nullable=False)  # L2 归一化后的 float 向量 JSON
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    def get_vector(self) -> list[float]:
        try:
            vec = json.loads(self.embedding_json or '[]')
            return vec if isinstance(vec, list) else []
        except (ValueError, TypeError):
            return []
