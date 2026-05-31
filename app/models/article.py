from app import db
from datetime import datetime

article_tags = db.Table('article_tags',
    db.Column('article_id', db.Integer, db.ForeignKey('articles.id'), primary_key=True),
    db.Column('tag_id', db.Integer, db.ForeignKey('tags.id'), primary_key=True)
)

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

    def to_dict(self, include_tags=True):
        result = {
            'id': self.id,
            'title': self.title,
            'content': self.content,
            'author': self.author.to_dict() if self.author else None,
            'category': self.category.to_dict() if self.category else None,
            'created_at': self.created_at.isoformat(),
            'updated_at': self.updated_at.isoformat(),
            'comment_count': len(self.comments)
        }
        if include_tags:
            result['tags'] = [tag.to_dict() for tag in self.tags]
        return result
