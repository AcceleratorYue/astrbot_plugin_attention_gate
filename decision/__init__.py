"""主动回复判定：结果对象、本地语义信号与策略。"""

from .features import (
    answer_like,
    closing_marker,
    explicit_stop,
    is_question,
    local_semantic_signals,
    text_similarity,
)
from .policy import (
    DEFAULT_THRESHOLDS,
    PENALTIES,
    WEIGHTS,
    decide_legacy,
    decide_semantic,
)
from .result import (
    ACTION_REPLY,
    ACTION_SILENCE,
    ACTION_WAIT,
    POLICY_VERSION,
    DecisionResult,
    make_result,
)

__all__ = [
    "ACTION_REPLY",
    "ACTION_SILENCE",
    "ACTION_WAIT",
    "DEFAULT_THRESHOLDS",
    "PENALTIES",
    "POLICY_VERSION",
    "WEIGHTS",
    "DecisionResult",
    "answer_like",
    "closing_marker",
    "decide_legacy",
    "decide_semantic",
    "explicit_stop",
    "is_question",
    "local_semantic_signals",
    "make_result",
    "text_similarity",
]
