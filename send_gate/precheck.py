"""发送前二次复核：撤回、他人已答、话题结束、重复目标。

设计原则（对应 v0.10 方案第 5 节）：
- 目标被撤回不等于必须终止：默认去掉引用，允许对“撤回”做反应；
- 他人已答不等于必须终止：补充/附和/纠错可发，纯重复才 drop；
- 只有明确终止（“别说了/不用回”）和重复目标才直接 drop。
"""

from __future__ import annotations

import re
from typing import Any

try:  # 包内加载
    from ..decision.features import explicit_stop, text_similarity
except ImportError:  # 兼容测试直接 import send_gate 的场景
    from decision.features import explicit_stop, text_similarity

PRECHECK_SNAPSHOT_EXTRA = "send_gate_pre_send_snapshot"

ACTION_KEEP = "keep"
ACTION_STRIP_QUOTE = "strip_quote"
ACTION_REWRITE_GUARD = "rewrite_guard"
ACTION_REJUDGE = "rejudge"
ACTION_DROP = "drop"

DEFAULT_POLICIES: dict[str, str] = {
    "recall": "reaction_allowed",  # reaction_allowed / drop / keep
    "answered": "allow_if_value",  # allow_if_value / drop
    "closed": "drop",  # drop / keep
    "new_message": "guard_on_new",  # guard_on_new / revalidate / keep
}

_PLAIN_RE = re.compile(r"\s+")
_TOPIC_SHIFT_RE = re.compile(r"(算了[吧啦嘛呢]?|没事了|不用(了|回|管)|不问了|当我没说|换个话题|不说这个|不聊了|先睡了|晚安)")


def _as_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _normalize(text: Any) -> str:
    return _PLAIN_RE.sub("", str(text or ""))


def evaluate_precheck(
    *,
    target_message_id: str,
    completion_text: str,
    quote_target_id: str = "",
    recalled: bool = False,
    closed: bool = False,
    answer_texts: list[str] | None = None,
    new_message_count: int = 0,
    new_messages_text: str = "",
    duplicate_target: bool = False,
    policies: dict[str, str] | None = None,
    revalidate_threshold: float = 0.62,
) -> dict[str, Any]:
    """返回 ``{action, reasons, details}``，不修改 event。"""

    policy = dict(DEFAULT_POLICIES)
    if policies:
        policy.update({str(k): str(v) for k, v in policies.items() if v})
    completion = _normalize(completion_text)
    reasons: list[str] = []
    details: dict[str, Any] = {
        "recalled": bool(recalled),
        "closed": bool(closed),
        "answer_count": len(answer_texts or []),
        "new_message_count": int(new_message_count),
        "duplicate_target": bool(duplicate_target),
        "policy": policy,
    }

    if duplicate_target:
        reasons.append("duplicate_target")
        return {
            "action": ACTION_DROP,
            "reasons": reasons,
            "details": details,
        }

    if recalled:
        reasons.append("target_recalled")
        recall_policy = policy.get("recall", "reaction_allowed")
        if recall_policy == "drop":
            return {
                "action": ACTION_DROP,
                "reasons": reasons,
                "details": details,
            }
        if recall_policy == "reaction_allowed" and quote_target_id:
            reasons.append("strip_recalled_quote")
            return {
                "action": ACTION_STRIP_QUOTE,
                "reasons": reasons,
                "details": details,
            }
        return {"action": ACTION_KEEP, "reasons": reasons, "details": details}

    if closed:
        reasons.append("conversation_closed")
        if policy.get("closed", "drop") == "drop":
            return {
                "action": ACTION_DROP,
                "reasons": reasons,
                "details": details,
            }

    answers = [
        text for text in (answer_texts or []) if _normalize(text)
    ]
    if answers:
        similarity = max(
            (text_similarity(completion, text) for text in answers),
            default=0.0,
        )
        details["max_answer_similarity"] = round(similarity, 3)
        details["completion_len"] = len(completion)
        reasons.append(f"already_answered(sim={similarity:.2f})")
        answered_policy = policy.get("answered", "allow_if_value")
        if answered_policy == "drop":
            return {
                "action": ACTION_DROP,
                "reasons": reasons,
                "details": details,
            }
        # 纯重复/极短附和且与他人答案高度重合时才拦截。
        if similarity >= revalidate_threshold or (
            len(completion) <= 12 and similarity >= 0.45
        ):
            reasons.append("duplicate_answer")
            return {
                "action": ACTION_DROP,
                "reasons": reasons,
                "details": details,
            }

    if new_message_count > 0:
        reasons.append(f"new_messages({new_message_count})")
        np = policy.get("new_message", "guard_on_new")
        if np == "guard_on_new":
            shifted = bool(new_messages_text and _TOPIC_SHIFT_RE.search(str(new_messages_text)))
            if shifted:
                reasons.append("new_message_topic_shift")
                details["topic_shift"] = True
                return {"action": ACTION_DROP, "reasons": reasons, "details": details}
            if int(new_message_count or 0) >= 3 and quote_target_id:
                reasons.append("strip_stale_quote_many_new_msgs")
                details["stale_quote"] = True
                return {
                    "action": ACTION_STRIP_QUOTE,
                    "reasons": reasons,
                    "details": details,
                }
            details["guard_on_new"] = "keep_natural"
        elif np == "revalidate":
            reasons.append("revalidate_recorded")

    return {"action": ACTION_KEEP, "reasons": reasons, "details": details}


def snapshot_from_event(event: Any) -> dict[str, Any] | None:
    try:
        snapshot = event.get_extra(PRECHECK_SNAPSHOT_EXTRA)
    except Exception:
        return None
    return snapshot if isinstance(snapshot, dict) else None


def should_drop_text(text: str) -> bool:
    """便捷函数：明确终止语直接视为 closed。"""

    return explicit_stop(text)


def completion_plain_text(result: Any) -> str:
    """从发送结果链中提取纯文本，供重复度判断。"""

    chain = getattr(result, "chain", None) if result is not None else None
    if not chain:
        return ""
    parts: list[str] = []
    for component in chain:
        text = getattr(component, "text", None)
        if isinstance(text, str):
            parts.append(text)
    return "".join(parts)
