import json
from datetime import datetime
from app import db


class ArticleChunk(db.Model):
    """
    文章向量切片表（SQLite 轻量级 Hybrid RAG 的核心存储表）。

    设计思路（适配 1 GB 内存小 VPS，零独立向量数据库）：
    1. 一篇长文章会被按 Markdown 标题 + 滑窗切成多个逻辑片段（Chunk），每个 Chunk 对应表里一行；
    2. 80~500 篇个人博客大约产生 500~3000 行切片，每条 768 维 float 向量约 3 KB，总大小仅几 MB；
    3. 通过 content_hash + embedding_model 组合实现增量索引：文章内容没变就跳过，不重复消耗 Embedding API 额度。
    """
    __tablename__ = 'article_chunks'
    __table_args__ = (
        # 联合唯一约束：保证同一篇文章的第 N 个切片不会重复写入
        db.UniqueConstraint('article_id', 'chunk_index', name='uq_article_chunk_idx'),
    )

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    # 关联原文章 ID；删除文章时业务层也会显式清理切片，避免残留孤儿向量
    article_id = db.Column(db.Integer, db.ForeignKey('articles.id', ondelete='CASCADE'), nullable=False, index=True)
    # 切片在文章内的顺序号（从 0 开始），便于回溯切片在原文中的位置
    chunk_index = db.Column(db.Integer, nullable=False)
    # 该切片所属的 Markdown 章节标题（如 "二、核心机制"），既用于增强向量语义，也用于在执行记录中直观展示来源
    heading = db.Column(db.String(200), nullable=False, default='')
    # 切片正文内容（约 450~550 字，带 overlap 重叠上下文）
    content = db.Column(db.Text, nullable=False)
    # 原文章（标题+正文）的 SHA-256 哈希，用于判断文章是否发生变化以决定是否跳过重建索引
    content_hash = db.Column(db.String(64), nullable=False, index=True)
    # 记录生成该向量所用的 Embedding 模型名（不同模型的向量空间不兼容，检索时必须严格按模型名过滤）
    embedding_model = db.Column(db.String(64), nullable=False, default='gemini-embedding-001')
    # L2 归一化后的 float 向量 JSON 字符串（单位向量可直接通过点积计算余弦相似度）
    embedding_json = db.Column(db.Text, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    def get_vector(self) -> list[float]:
        """反序列化存储的向量 JSON；若数据损坏则安全返回空列表，避免拖垮整次检索"""
        try:
            vec = json.loads(self.embedding_json or '[]')
            return vec if isinstance(vec, list) else []
        except (ValueError, TypeError):
            return []
