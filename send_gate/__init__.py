"""统一消息发送门控：窗口、合并、ONNX 节奏与 Jev 完整性。"""

from .dryrun import (
    ACTIVE_CANDIDATE_EXTRA,
    DECISION_BUDGET_EXTRA,
    PRECHECK_SNAPSHOT_EXTRA,
    ROOT_EXTRA,
    ROOT_TICKET_EXTRA,
    SendGateObserver,
)
from .precheck import (
    ACTION_DROP,
    ACTION_KEEP,
    ACTION_REJUDGE,
    ACTION_REWRITE_GUARD,
    ACTION_STRIP_QUOTE,
    evaluate_precheck,
)
from .request_kind import RequestInfo, classify_request

__all__ = [
    "ACTIVE_CANDIDATE_EXTRA",
    "ACTION_DROP",
    "ACTION_KEEP",
    "ACTION_REJUDGE",
    "ACTION_REWRITE_GUARD",
    "ACTION_STRIP_QUOTE",
    "DECISION_BUDGET_EXTRA",
    "PRECHECK_SNAPSHOT_EXTRA",
    "ROOT_EXTRA",
    "ROOT_TICKET_EXTRA",
    "RequestInfo",
    "SendGateObserver",
    "classify_request",
    "evaluate_precheck",
]
