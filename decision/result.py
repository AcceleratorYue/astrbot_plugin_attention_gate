"""判定结果对象：所有门控层共用同一份可解释输出。"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

POLICY_VERSION = "2026-11-29.1"

ACTION_REPLY = "reply"
ACTION_WAIT = "wait"
ACTION_SILENCE = "silence"


@dataclass(slots=True)
class DecisionResult:
    """一次主动回复判定的完整结果。

    action:
        reply   允许进入发送门控
        wait    当前信息不完整，等同一用户后续消息再判断
        silence 本次不参与
    hard_vetoes:
        命中即终止的规则名，例如 ``risk``、``explicit_stop``。
    soft_vetoes:
        只降分/需要更强信号覆盖的否决，每项包含
        ``name`` / ``severity`` / ``overridden_by`` / ``detail``。
    """

    action: str
    score: float
    confidence: float
    hard_vetoes: list[str] = field(default_factory=list)
    soft_vetoes: list[dict[str, Any]] = field(default_factory=list)
    positive_signals: list[str] = field(default_factory=list)
    reason: str = ""
    policy_version: str = POLICY_VERSION
    decision_policy: str = "balanced"
    threshold: float = 0.0
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def is_reply(self) -> bool:
        return self.action == ACTION_REPLY

    @property
    def is_wait(self) -> bool:
        return self.action == ACTION_WAIT

    def active_soft_vetoes(self) -> list[dict[str, Any]]:
        return [item for item in self.soft_vetoes if not item.get("overridden_by")]

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "score": round(float(self.score), 4),
            "confidence": round(float(self.confidence), 4),
            "hard_vetoes": list(self.hard_vetoes),
            "soft_vetoes": [dict(item) for item in self.soft_vetoes],
            "positive_signals": list(self.positive_signals),
            "reason": self.reason,
            "policy_version": self.policy_version,
            "decision_policy": self.decision_policy,
            "threshold": round(float(self.threshold), 4),
            "details": dict(self.details),
        }


def make_result(
    action: str,
    score: float,
    reason: str,
    *,
    confidence: float = 0.0,
    hard_vetoes: list[str] | None = None,
    soft_vetoes: list[dict[str, Any]] | None = None,
    positive_signals: list[str] | None = None,
    decision_policy: str = "balanced",
    threshold: float = 0.0,
    details: dict[str, Any] | None = None,
) -> DecisionResult:
    """构造 DecisionResult，顺便统一类型。"""

    return DecisionResult(
        action=action,
        score=float(score),
        confidence=float(confidence),
        hard_vetoes=list(hard_vetoes or []),
        soft_vetoes=[dict(item) for item in (soft_vetoes or [])],
        positive_signals=list(positive_signals or []),
        reason=reason,
        decision_policy=decision_policy,
        threshold=float(threshold),
        details=dict(details or {}),
    )
