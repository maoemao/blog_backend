from datetime import datetime
from app import db
from app.agent.types import Preference


class AgentPreference(db.Model):
    """持久化长期记忆表（按 user_id 隔离，冲突原地覆盖，避免矛盾记录累积）"""
    __tablename__ = 'agent_preferences'

    user_id = db.Column(db.Integer, db.ForeignKey('users.id'), primary_key=True)
    scope = db.Column(db.String(80), nullable=False, default='all')
    quote = db.Column(db.String(300), nullable=False, default='')
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)


class BlogMemory:
    """基于 SQLite（SQLAlchemy）的用户博客检索偏好记忆模块"""

    def read(self, user_id: int) -> Preference | None:
        row = db.session.get(AgentPreference, user_id)
        if not row:
            return None
        return Preference(
            scope=row.scope,
            quote=row.quote,
            updated_at=row.updated_at.isoformat() if row.updated_at else '',
        )

    def save(self, user_id: int, scope: str, quote: str) -> Preference:
        now = datetime.utcnow()
        row = db.session.get(AgentPreference, user_id)
        if row:
            row.scope = scope
            row.quote = quote[:300]
            row.updated_at = now
        else:
            row = AgentPreference(
                user_id=user_id,
                scope=scope,
                quote=quote[:300],
                updated_at=now,
            )
            db.session.add(row)
        db.session.commit()
        return Preference(
            scope=row.scope,
            quote=row.quote,
            updated_at=row.updated_at.isoformat(),
        )
