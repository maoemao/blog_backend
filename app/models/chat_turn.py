import json
from datetime import datetime
from app import db


class ChatTurn(db.Model):
    """持久化保存用户的 AI 助手每轮对话记录（含问题、回复、引用文章与执行轨迹），支持分页加载"""
    __tablename__ = 'chat_turns'

    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), nullable=False, index=True)
    thread_id = db.Column(db.String(64), nullable=False, default='', index=True)
    question = db.Column(db.Text, nullable=False)
    answer = db.Column(db.Text, nullable=False, default='')
    status = db.Column(db.String(20), nullable=False, default='ok')  # ok | stopped | error
    model = db.Column(db.String(64), nullable=False, default='')
    steps = db.Column(db.Integer, nullable=False, default=0)
    duration_ms = db.Column(db.Integer, nullable=True)
    cited_articles_json = db.Column(db.Text, nullable=False, default='[]')
    trace_json = db.Column(db.Text, nullable=False, default='[]')
    feedback = db.Column(db.String(10), nullable=True)  # 'up' | 'down' | None
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, index=True)

    def to_dict(self):
        try:
            cited_articles = json.loads(self.cited_articles_json or '[]')
        except (ValueError, TypeError):
            cited_articles = []
        try:
            trace = json.loads(self.trace_json or '[]')
        except (ValueError, TypeError):
            trace = []

        return {
            'id': self.id,
            'thread_id': self.thread_id,
            'question': self.question,
            'answer': self.answer,
            'status': self.status,
            'model': self.model,
            'steps': self.steps,
            'duration_ms': self.duration_ms,
            'cited_articles': cited_articles,
            'trace': trace,
            'feedback': self.feedback,
            'created_at': self.created_at.isoformat() + 'Z' if self.created_at else None,
        }
