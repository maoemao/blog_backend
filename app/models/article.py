import re
from datetime import datetime
from app import db

article_tags = db.Table('article_tags',
    db.Column('article_id', db.Integer, db.ForeignKey('articles.id'), primary_key=True),
    db.Column('tag_id', db.Integer, db.ForeignKey('tags.id'), primary_key=True)
)


def _extract_description(content: str, max_lines: int = 3, max_chars: int = 160) -> str:
    """提取文章前三行有效正文作为纯文本描述（去除 Markdown 语法和首行重复标题）"""
    if not content:
        return ''
    text = re.sub(r'```[\s\S]*?```', ' ', content)
    lines = []
    for raw in text.replace('\r\n', '\n').splitlines():
        line = raw.strip()
        if not line or line.startswith('---') or line.startswith('|'):
            continue
        # 跳过一级标题（已作为 title 展示）
        if re.match(r'^#\s+', line):
            continue
        cleaned = re.sub(r'!\[([^\]]*)\]\([^)]+\)', r'\1', line)
        cleaned = re.sub(r'\[([^\]]+)\]\([^)]+\)', r'\1', cleaned)
        cleaned = re.sub(r'^[#>\*\-\+\d\.\s]+', '', cleaned)
        cleaned = re.sub(r'[*`~_]', '', cleaned).strip()
        if cleaned:
            lines.append(cleaned)
        if len(lines) >= max_lines:
            break

    desc = ' '.join(lines).strip()
    if len(desc) > max_chars:
        desc = desc[:max_chars].rstrip() + '...'
    return desc


class Article(db.Model):
    __tablename__ = 'articles'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    title = db.Column(db.String(200), nullable=False)
    content = db.Column(db.Text, nullable=False)
    author_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey('categories.id'), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    category = db.relationship('Category', backref='articles')
    tags = db.relationship('Tag', secondary=article_tags, backref=db.backref('articles', lazy=True))
    comments = db.relationship('Comment', backref='article', lazy=True, cascade='all, delete-orphan')

    def to_dict(self, include_tags=True, include_content=True):
        result = {
            'id': self.id,
            'title': self.title,
            'description': _extract_description(self.content),
            'author': self.author.to_dict() if self.author else None,
            'category': self.category.to_dict() if self.category else None,
            'created_at': self.created_at.isoformat(),
            'updated_at': self.updated_at.isoformat(),
            'comment_count': len(self.comments)
        }
        if include_content:
            result['content'] = self.content
        if include_tags:
            result['tags'] = [tag.to_dict() for tag in self.tags]
        return result
