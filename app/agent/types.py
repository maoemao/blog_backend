from dataclasses import dataclass, field
from typing import Any


@dataclass
class Preference:
    """持久化在 SQLite 中的用户博客检索偏好"""
    scope: str          # 'all' 或具体模块名（如 '博客搭建' / 'AI聊天模块' / 'Agent 学习手册'）
    quote: str          # 触发保存的用户原话
    updated_at: str     # ISO 时间戳

    def to_dict(self) -> dict[str, Any]:
        return {
            'scope': self.scope,
            'quote': self.quote,
            'updated_at': self.updated_at,
        }


@dataclass
class ToolCall:
    """模型发起的一次工具调用请求"""
    id: str
    name: str
    arguments: dict[str, Any]
    thought_signature: str | None = None

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            'id': self.id,
            'type': 'function',
            'function': {
                'name': self.name,
                'arguments': self.arguments,
            },
        }
        if self.thought_signature:
            d['thought_signature'] = self.thought_signature
        return d


@dataclass
class AssistantReply:
    """模型单步决策返回：要么带 tool_calls，要么带最终文本 content"""
    content: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {'role': 'assistant', 'content': self.content}
        if self.tool_calls:
            d['tool_calls'] = [tc.to_dict() for tc in self.tool_calls]
        return d


@dataclass
class TraceStep:
    """单步执行记录（行车记录仪），直接对应前端右侧执行记录折叠条目"""
    node: str           # 'memory' | 'model' | 'tools' | 'publish' | 'done' | 'stop'
    title: str
    detail: Any = None

    def to_dict(self) -> dict[str, Any]:
        return {
            'node': self.node,
            'title': self.title,
            'detail': self.detail,
        }


@dataclass
class TurnResult:
    """一轮 run_turn 结束后的完整返回值"""
    status: str         # 'ok' | 'stopped'
    answer: str
    steps: int
    trace: list[TraceStep] = field(default_factory=list)
    memory: Preference | None = None
    cited_articles: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            'status': self.status,
            'answer': self.answer,
            'steps': self.steps,
            'trace': [t.to_dict() for t in self.trace],
            'memory': self.memory.to_dict() if self.memory else None,
            'cited_articles': self.cited_articles,
        }
