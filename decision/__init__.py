"""判定基础工具：本地词法特征与判定动作常量（LLM Planner 架构下不再使用概率加权策略）。"""

from .features import (
    answer_like,
    closing_marker,
    explicit_stop,
    is_question,
    text_similarity,
)
from .result import ACTION_REPLY, ACTION_SILENCE, ACTION_WAIT, DecisionResult

__all__ = [
    "ACTION_REPLY",
    "ACTION_SILENCE",
    "ACTION_WAIT",
    "DecisionResult",
    "answer_like",
    "closing_marker",
    "explicit_stop",
    "is_question",
    "text_similarity",
]
