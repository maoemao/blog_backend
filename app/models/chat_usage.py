from datetime import datetime
from app import db


class ChatUsage(db.Model):
    """记录每个用户每日的 AI 对话次数，用于服务端硬限流（默认 50 次/天）"""
    __tablename__ = 'chat_usages'
    __table_args__ = (
        db.UniqueConstraint('user_id', 'usage_date', name='uq_chat_usage_user_date'),
    )

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    usage_date = db.Column(db.String(10), nullable=False, index=True)  # YYYY-MM-DD (UTC+8)
    count = db.Column(db.Integer, nullable=False, default=0)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    def to_dict(self, limit):
        remaining = max(0, limit - self.count)
        return {
            'date': self.usage_date,
            'used': self.count,
            'limit': limit,
            'remaining': remaining,
        }
